# pyrefly: ignore [missing-import]
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, abort
from config import Config
from database import db, init_db
from models import Lote, PagoCompra, Producto, Venta, DetalleVenta, Compra, DetalleCompra, Usuario, Turno, SalidaCaja, RegistroCambio, \
    PRESENTACIONES, UNIDADES_BLISTER_DEFECTO, UNIDADES_CAJA_DEFECTO, DESCUENTO_MAX_DEFECTO
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from datetime import date, datetime, timedelta
from sqlalchemy import func, extract, case, or_
from sqlalchemy.orm import selectinload
import json
import math
import os
from functools import wraps
import pandas as pd
from io import BytesIO
import io
from flask import send_file, make_response
import qrcode
import base64
from helpers import numero_a_letras
import inventario
import respaldos


app = Flask(__name__)
app.config.from_object(Config)
init_db(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Por favor, inicie sesión para acceder a esta página.'
login_manager.login_message_category = 'warning'

@login_manager.user_loader
def load_user(user_id):
    id_usuario = user_id.partition(':')[0]
    usuario = db.session.get(Usuario, int(id_usuario)) if id_usuario.isdigit() else None
    if usuario and usuario.activo and usuario.get_id() == user_id:
        return usuario
    return None

app.jinja_env.globals.update(numero_a_letras=numero_a_letras)

# Unidades físicas vendidas por línea: stock, precio_compra y reportes se llevan por unidad.
# Las líneas muy antiguas sin unidades registradas se vendieron por unidad.
UNIDADES_VENDIDAS = case(
    (DetalleVenta.unidades_descontadas > 0, DetalleVenta.unidades_descontadas),
    else_=DetalleVenta.cantidad
)


# Costo de cada línea con el costo del día de la venta
COSTO_VENDIDO = UNIDADES_VENDIDAS * func.coalesce(DetalleVenta.costo_unitario, Producto.precio_compra)


def costo_detalle(detalle):
    costo = detalle.costo_unitario if detalle.costo_unitario is not None else detalle.producto.precio_compra
    return (detalle.unidades_descontadas or detalle.cantidad) * costo


def cambiar_costo(producto, nuevo, corregir_ventas=False):
    """Cambia el costo por unidad sin alterar la ganancia de ventas pasadas.

    corregir_ventas: el costo anterior estaba mal, así que también se corrige en esas ventas.
    """
    lineas = DetalleVenta.query.filter_by(producto_id=producto.id)
    if corregir_ventas:
        lineas.update({'costo_unitario': nuevo})
    else:
        lineas.filter(DetalleVenta.costo_unitario.is_(None)).update({'costo_unitario': producto.precio_compra})
    producto.precio_compra = nuevo


def corregir_costo(producto, equivocado, correcto, desde):
    """Corrige el costo que dejó una compra, también en las ventas hechas con él desde entonces."""
    DetalleVenta.query.filter(
        DetalleVenta.producto_id == producto.id,
        func.abs(DetalleVenta.costo_unitario - equivocado) < 0.00001,
        DetalleVenta.venta_id.in_(db.session.query(Venta.id).filter(Venta.fecha >= desde))
    ).update({'costo_unitario': correcto}, synchronize_session=False)
    if abs(producto.precio_compra - equivocado) < 0.00001:
        cambiar_costo(producto, correcto)


def leer_fecha(texto):
    """Fecha AAAA-MM-DD, o None si está vacía."""
    if not texto:
        return None
    try:
        return datetime.strptime(texto, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        raise ValueError('La fecha no es válida.')


def solo_admin(vista):
    """Permite la página solo al administrador."""
    @wraps(vista)
    @login_required
    def protegida(*args, **kwargs):
        if not current_user.is_admin:
            if request.is_json:
                return jsonify({'error': 'No tienes permisos para realizar esta acción.'}), 403
            flash('No tienes permisos para realizar esta acción.', 'danger')
            return redirect(url_for('dashboard'))
        return vista(*args, **kwargs)
    return protegida


def turno_abierto():
    """Turno de caja abierto del usuario actual, o None."""
    return Turno.query.filter_by(usuario_id=current_user.id, cerrado_en=None).first()


def obtener_venta(id):
    """Venta visible para el usuario actual: el rol normal solo accede a las suyas."""
    venta = Venta.query.get_or_404(id)
    if not current_user.is_admin and venta.usuario_id != current_user.id:
        abort(404)
    return venta


def puede_editar_venta(venta):
    """El rol normal solo corrige ventas de su turno abierto, para no alterar una caja ya cerrada."""
    if current_user.is_admin:
        return True
    return (venta.usuario_id == current_user.id and venta.turno is not None
            and venta.turno.cerrado_en is None)


app.jinja_env.globals.update(puede_editar_venta=puede_editar_venta)


def leer_monto(campo):
    """Monto en soles del formulario; None si se dejó vacío."""
    valor = (request.form.get(campo) or '').strip().replace(',', '.')
    if not valor:
        return None
    try:
        monto = float(valor)
    except ValueError:
        monto = -1
    if not math.isfinite(monto) or monto < 0:
        raise ValueError('El monto debe ser un número mayor o igual que cero.')
    return round(monto, 2)


def registrar_cambio(accion, detalle):
    """Anota un cambio en la misma transacción que lo realiza."""
    db.session.add(RegistroCambio(usuario=current_user.email, accion=accion, detalle=detalle))


def describir_venta(venta):
    lineas = [f"{d.cantidad} {d.etiqueta_presentacion or 'Unidad'} {d.producto.nombre} a S/.{d.precio_unitario:.2f}"
              for d in venta.detalles]
    return (f"S/.{venta.total:.2f}, {venta.metodo_pago or 'Efectivo'}, descuento {venta.descuento:g}%, "
            f"{venta.cliente or 'Cliente General'}: " + '; '.join(lineas))


def leer_descuento(data, permitido=0.0):
    """Descuento (%) de la venta, dentro del límite del usuario o del que ya tenía la venta."""
    try:
        descuento = float(data.get('descuento') or 0)
    except (TypeError, ValueError):
        descuento = -1
    if not 0 <= descuento <= 100:
        raise ValueError('El descuento debe estar entre 0 y 100.')
    if not current_user.is_admin and descuento > max(current_user.descuento_max, permitido):
        raise ValueError(f'Tu descuento máximo es {current_user.descuento_max:g}%.')
    return descuento


def precio_de_venta(producto, presentacion, item, anteriores=()):
    """Precio de la línea. El rol normal solo usa el precio de lista o el que ya tenía la venta."""
    lista = {'Blíster': producto.precio_blister, 'Caja': producto.precio_caja}.get(presentacion, producto.precio_venta)
    enviado = float(item.get('precio_unitario') or 0)
    if not math.isfinite(enviado):
        raise ValueError('Precio no válido.')
    if current_user.is_admin:
        return enviado if enviado > 0 else (lista or producto.precio_venta)
    permitidos = [p for p in (*anteriores, lista) if p]
    if not permitidos:
        raise ValueError(f'{producto.nombre} no tiene precio por {presentacion.lower()}.')
    if enviado <= 0:
        return permitidos[0]
    for precio in permitidos:
        if abs(precio - enviado) < 0.005:
            return precio
    raise ValueError(f'El precio de {producto.nombre} no coincide con el registrado. Recarga la página.')


def validar_item(item):
    """Devuelve (cantidad, presentacion) de un item de venta o compra, o lanza ValueError."""
    presentacion = item.get('presentacion') or 'Unidad'
    if presentacion not in PRESENTACIONES:
        raise ValueError(f'Presentación no válida: {presentacion}')
    cantidad = item.get('cantidad')
    if type(cantidad) is not int or cantidad < 1:
        raise ValueError('La cantidad debe ser un número entero mayor que cero')
    return cantidad, presentacion


def leer_precio_compra(unidades_por_blister, unidades_por_caja):
    """Costo por unidad a partir del costo ingresado por unidad, blíster o caja."""
    divisor = {'Blíster': unidades_por_blister, 'Caja': unidades_por_caja}.get(
        request.form.get('precio_compra_por'), 1)
    return float(request.form['precio_compra']) / divisor


def leer_unidades(campo, actual):
    """Lee unidades por presentación del formulario; si no viene el campo conserva el valor actual."""
    valor = request.form.get(campo)
    if not valor:
        return actual
    try:
        unidades = int(valor)
    except ValueError:
        unidades = 0
    if unidades < 1:
        raise ValueError('Las unidades por blíster y por caja deben ser números enteros mayores que cero.')
    return unidades

# Contraseñas de los usuarios por defecto: están en el código, así que se pide cambiarlas al entrar
CLAVES_INICIALES = ('admin123', 'usuario123')
LARGO_MINIMO_CLAVE = 8

with app.app_context():
    # Crear usuarios por defecto si no existen
    if not Usuario.query.filter_by(email='admin@farmacia.com').first():
        admin = Usuario(email='admin@farmacia.com', rol='admin')
        admin.set_password('admin123')
        db.session.add(admin)
        
    if not Usuario.query.filter_by(email='usuario@farmacia.com').first():
        normal = Usuario(email='usuario@farmacia.com', rol='normal')
        normal.set_password('usuario123')
        db.session.add(normal)
        
    db.session.commit()
# ========================================================
#  AUTENTICACIÓN
# ========================================================
@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
        
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        
        user = Usuario.query.filter(func.lower(Usuario.email) == email).first()
        if user and user.check_password(password) and not user.activo:
            flash('Tu cuenta está desactivada. Habla con el administrador.', 'danger')
        elif user and user.check_password(password):
            login_user(user)
            if password in CLAVES_INICIALES:
                flash('Estás usando la contraseña inicial, que no es segura. Cámbiala ahora.', 'warning')
                return redirect(url_for('mi_cuenta'))
            # Solo páginas de este sitio: un enlace engañoso podría llevar a otro
            next_page = request.args.get('next') or ''
            interna = next_page.startswith('/') and not next_page.startswith(('//', '/\\'))
            return redirect(next_page if interna else url_for('dashboard'))
        else:
            flash('Correo o contraseña incorrectos', 'danger')
            
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

def validar_clave(clave, repetida):
    if len(clave) < LARGO_MINIMO_CLAVE:
        raise ValueError(f'La contraseña debe tener al menos {LARGO_MINIMO_CLAVE} caracteres.')
    if clave in CLAVES_INICIALES:
        raise ValueError('Elige una contraseña distinta de la inicial.')
    if clave != repetida:
        raise ValueError('Las dos contraseñas no coinciden.')


@app.route('/mi-cuenta', methods=['GET', 'POST'])
@login_required
def mi_cuenta():
    if request.method == 'POST':
        nueva = request.form.get('nueva') or ''
        try:
            if not current_user.check_password(request.form.get('actual') or ''):
                raise ValueError('La contraseña actual no es correcta.')
            validar_clave(nueva, request.form.get('repetida'))
        except ValueError as e:
            flash(str(e), 'danger')
            return redirect(url_for('mi_cuenta'))
        usuario = db.session.get(Usuario, current_user.id)
        usuario.set_password(nueva)
        db.session.commit()
        login_user(usuario)  # renueva esta sesión; las demás se cierran
        flash('✅ Contraseña cambiada.', 'success')
        return redirect(url_for('dashboard'))
    return render_template('mi_cuenta.html', largo_minimo=LARGO_MINIMO_CLAVE)


# ========================================================
#  USUARIOS
# ========================================================
def leer_descuento_max():
    try:
        valor = float((request.form.get('descuento_max') or '').replace(',', '.'))
    except ValueError:
        valor = -1
    if not 0 <= valor <= 100:
        raise ValueError('El descuento máximo debe estar entre 0 y 100.')
    return valor


@app.route('/usuarios')
@login_required
def usuarios_lista():
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('dashboard'))

    usuarios = Usuario.query.order_by(Usuario.activo.desc(), Usuario.email).all()
    return render_template('usuarios.html', usuarios=usuarios, largo_minimo=LARGO_MINIMO_CLAVE,
                           descuento_defecto=DESCUENTO_MAX_DEFECTO)


@app.route('/usuarios/nuevo', methods=['POST'])
@login_required
def usuario_nuevo():
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('dashboard'))

    email = (request.form.get('email') or '').strip().lower()
    clave = request.form.get('clave') or ''
    rol = request.form.get('rol')
    try:
        if '@' not in email or len(email) > 120:
            raise ValueError('Escribe un correo válido.')
        if rol not in ('normal', 'admin'):
            raise ValueError('Elige un rol válido.')
        if Usuario.query.filter(func.lower(Usuario.email) == email).first():
            raise ValueError('Ya existe un usuario con ese correo.')
        validar_clave(clave, request.form.get('repetida'))
        usuario = Usuario(email=email, rol=rol, descuento_max=leer_descuento_max())
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('usuarios_lista'))
    usuario.set_password(clave)
    db.session.add(usuario)
    registrar_cambio('Usuario creado', f'{email} ({rol})')
    db.session.commit()
    flash('✅ Usuario creado.', 'success')
    return redirect(url_for('usuarios_lista'))


@app.route('/usuarios/<int:id>/<accion>', methods=['POST'])
@login_required
def usuario_accion(id, accion):
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('dashboard'))

    usuario = Usuario.query.get_or_404(id)
    try:
        if accion == 'clave':
            clave = request.form.get('clave') or ''
            validar_clave(clave, clave)
            usuario.set_password(clave)
            registrar_cambio('Contraseña cambiada', usuario.email)
        elif accion == 'descuento':
            anterior, usuario.descuento_max = usuario.descuento_max, leer_descuento_max()
            registrar_cambio('Descuento máximo', f'{usuario.email}: {anterior:g}% → {usuario.descuento_max:g}%')
        elif accion == 'estado':
            if usuario.id == current_user.id:
                raise ValueError('No puedes desactivar tu propia cuenta.')
            usuario.activo = not usuario.activo
            registrar_cambio('Usuario activado' if usuario.activo else 'Usuario desactivado', usuario.email)
        else:
            abort(404)
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('usuarios_lista'))
    db.session.commit()
    if usuario.id == current_user.id:
        login_user(usuario)
    flash('✅ Usuario actualizado.', 'success')
    return redirect(url_for('usuarios_lista'))


@app.route('/registro')
@login_required
def registro():
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('dashboard'))

    cambios = RegistroCambio.query.order_by(RegistroCambio.id.desc()).limit(300).all()
    return render_template('registro.html', cambios=cambios)


# ========================================================
#  DASHBOARD
# ========================================================
@app.route('/')
@login_required
def dashboard():
    total_productos = Producto.query.filter_by(activo=True).count()
    productos_stock_bajo = Producto.query.filter(Producto.activo, Producto.stock <= Producto.stock_minimo, Producto.stock > 0).all()
    productos_sin_stock = Producto.query.filter(Producto.activo, Producto.stock == 0).all()

    hoy = datetime.now().date()
    umbral_vencimiento = hoy + timedelta(days=180)
    lotes_por_vencer = Lote.query.filter(
        Lote.fecha_vencimiento <= umbral_vencimiento,
        Lote.cantidad > 0
    ).order_by(Lote.fecha_vencimiento).all()

    # El rol normal solo ve las alertas de productos, sin montos ni gráficas
    if not current_user.is_admin:
        return render_template('dashboard.html',
                               total_productos=total_productos,
                               productos_stock_bajo=productos_stock_bajo,
                               productos_sin_stock=productos_sin_stock,
                               lotes_por_vencer=lotes_por_vencer,
                               hoy=hoy)

    inicio_dia = datetime.combine(hoy, datetime.min.time())
    fin_dia = datetime.combine(hoy, datetime.max.time())

    ventas_hoy = Venta.query.filter(Venta.fecha.between(inicio_dia, fin_dia)).all()
    total_ventas_hoy = sum(v.total for v in ventas_hoy)
    num_ventas_hoy = len(ventas_hoy)

    costo_ventas_hoy = sum(costo_detalle(d) for v in ventas_hoy for d in v.detalles)
    ganancia_hoy = total_ventas_hoy - costo_ventas_hoy
    margen_hoy = round((ganancia_hoy / total_ventas_hoy * 100), 1) if total_ventas_hoy > 0 else 0

    # Ventas últimos 7 días para gráfico
    ventas_semana = []
    for i in range(6, -1, -1):
        dia = hoy - timedelta(days=i)
        inicio = datetime.combine(dia, datetime.min.time())
        fin = datetime.combine(dia, datetime.max.time())
        total_dia = db.session.query(func.coalesce(func.sum(Venta.total), 0)).filter(
            Venta.fecha.between(inicio, fin)
        ).scalar()
        # Calcular costo de los productos vendidos ese día
        costo_dia = db.session.query(
            func.coalesce(func.sum(COSTO_VENDIDO), 0)
        ).select_from(DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id
        ).join(Producto, DetalleVenta.producto_id == Producto.id
        ).filter(Venta.fecha.between(inicio, fin)).scalar()
        ganancia_dia = float(total_dia) - float(costo_dia)
        ventas_semana.append({
            'dia': dia.strftime('%d/%m'),
            'total': float(total_dia),
            'ganancia': round(ganancia_dia, 2)
        })

    # Productos más vendidos y menos vendidos (Top 5 / Bottom 5)
    # Total de cantidad vendida por producto
    ventas_por_producto = db.session.query(
        Producto.nombre,
        func.sum(UNIDADES_VENDIDAS).label('total_vendido')
    ).join(DetalleVenta, Producto.id == DetalleVenta.producto_id).group_by(Producto.nombre).subquery()

    top_productos = db.session.query(
        ventas_por_producto.c.nombre,
        ventas_por_producto.c.total_vendido
    ).order_by(ventas_por_producto.c.total_vendido.desc()).limit(5).all()

    bottom_productos = db.session.query(
        ventas_por_producto.c.nombre,
        ventas_por_producto.c.total_vendido
    ).order_by(ventas_por_producto.c.total_vendido.asc()).limit(5).all()

    return render_template('dashboard.html',
                           total_productos=total_productos,
                           productos_stock_bajo=productos_stock_bajo,
                           productos_sin_stock=productos_sin_stock,
                           total_ventas_hoy=total_ventas_hoy,
                           num_ventas_hoy=num_ventas_hoy,
                           ganancia_hoy=ganancia_hoy,
                           margen_hoy=margen_hoy,
                           ventas_semana=json.dumps(ventas_semana),
                           top_productos=top_productos,
                           bottom_productos=bottom_productos,
                           lotes_por_vencer=lotes_por_vencer,
                           hoy=hoy)


# ========================================================
#  PRODUCTOS
# ========================================================
@app.route('/productos')
@login_required
def productos_lista():
    buscar = request.args.get('buscar', '')
    desactivados = current_user.is_admin and request.args.get('desactivados') == '1'
    consulta = Producto.query.filter_by(activo=not desactivados)
    if buscar:
        productos = consulta.filter(or_(
            Producto.nombre.ilike(f'%{buscar}%'),
            Producto.categoria.ilike(f'%{buscar}%'),
            Producto.descripcion.ilike(f'%{buscar}%'),
            Producto.laboratorio.ilike(f'%{buscar}%'),
            Producto.codigo_barras.ilike(f'%{buscar}%')
        )).order_by(Producto.nombre).all()
    else:
        productos = consulta.order_by(Producto.nombre).all()

    # El costo solo lo ven los administradores
    revisar = current_user.is_admin and request.args.get('revisar') == '1'
    num_por_revisar = sum(p.costo_por_revisar for p in productos) if current_user.is_admin else 0
    if revisar:
        productos = [p for p in productos if p.costo_por_revisar]
    return render_template('productos/lista.html', productos=productos, buscar=buscar,
                           revisar=revisar, num_por_revisar=num_por_revisar, desactivados=desactivados)


def laboratorios_usados():
    """Laboratorios ya registrados, para sugerirlos y no escribirlos de dos formas."""
    return [l for l, in db.session.query(Producto.laboratorio).filter(Producto.laboratorio.isnot(None))
            .distinct().order_by(Producto.laboratorio)]


@app.route('/productos/nuevo', methods=['GET', 'POST'])
@login_required
def producto_nuevo():
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('productos_lista'))
        
    if request.method == 'POST':
        fecha_venc = request.form.get('fecha_vencimiento')
        if fecha_venc:
            fecha_venc = datetime.strptime(fecha_venc, '%Y-%m-%d').date()
        else:
            fecha_venc = None
            
        precio_blister = request.form.get('precio_blister')
        precio_blister = float(precio_blister) if precio_blister else 0.0
        precio_caja = request.form.get('precio_caja')
        precio_caja = float(precio_caja) if precio_caja else 0.0

        try:
            unidades_por_blister = leer_unidades('unidades_por_blister', UNIDADES_BLISTER_DEFECTO)
            unidades_por_caja = leer_unidades('unidades_por_caja', UNIDADES_CAJA_DEFECTO)
        except ValueError as e:
            flash(str(e), 'danger')
            return redirect(url_for('producto_nuevo'))

        producto = Producto(
            nombre=request.form['nombre'],
            descripcion=request.form.get('descripcion', ''),
            categoria=request.form.get('categoria', 'General'),
            laboratorio=request.form.get('laboratorio', '').strip()[:100] or None,
            lote=request.form.get('lote', ''),
            codigo_barras=request.form.get('codigo_barras', ''),
            precio_compra=leer_precio_compra(unidades_por_blister, unidades_por_caja),
            precio_venta=float(request.form['precio_venta']),
            stock=max(0, request.form.get('stock', type=int, default=0)),
            stock_minimo=max(0, request.form.get('stock_minimo', type=int, default=5)),
            fecha_vencimiento=fecha_venc,
            precio_blister=precio_blister,
            precio_caja=precio_caja,
            unidades_por_blister=unidades_por_blister,
            unidades_por_caja=unidades_por_caja
        )
        db.session.add(producto)
        db.session.flush()
        inventario.nivelar(producto)  # el stock inicial es su primer lote
        db.session.commit()
        flash('✅ Producto creado exitosamente.', 'success')
        if request.args.get('volver') == 'compra':
            return redirect(url_for('compra_nueva'))
        return redirect(url_for('productos_lista'))
    return render_template('productos/formulario.html', producto=None, laboratorios=laboratorios_usados())


@app.route('/productos/<int:id>/editar', methods=['GET', 'POST'])
@login_required
def producto_editar(id):
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('productos_lista'))
        
    producto = Producto.query.get_or_404(id)
    if request.method == 'POST':
        fecha_venc = request.form.get('fecha_vencimiento')
        if fecha_venc:
            fecha_venc = datetime.strptime(fecha_venc, '%Y-%m-%d').date()
        else:
            fecha_venc = None
            
        precio_blister = request.form.get('precio_blister')
        precio_blister = float(precio_blister) if precio_blister else 0.0
        precio_caja = request.form.get('precio_caja')
        precio_caja = float(precio_caja) if precio_caja else 0.0

        try:
            unidades_por_blister = leer_unidades('unidades_por_blister', producto.unidades_por_blister)
            unidades_por_caja = leer_unidades('unidades_por_caja', producto.unidades_por_caja)
        except ValueError as e:
            flash(str(e), 'danger')
            return redirect(url_for('producto_editar', id=id))

        producto.nombre = request.form['nombre']
        producto.descripcion = request.form.get('descripcion', '')
        producto.categoria = request.form.get('categoria', 'General')
        producto.laboratorio = request.form.get('laboratorio', '').strip()[:100] or None
        producto.codigo_barras = request.form.get('codigo_barras', '')
        costo = leer_precio_compra(unidades_por_blister, unidades_por_caja)
        corregir_ventas = request.form.get('corregir_ventas') == '1'
        if corregir_ventas or abs(costo - producto.precio_compra) > 0.00001:  # el formulario redondea a 6 decimales
            cambiar_costo(producto, costo, corregir_ventas)
        producto.precio_venta = float(request.form['precio_venta'])
        producto.stock_minimo = max(0, request.form.get('stock_minimo', type=int, default=producto.stock_minimo))
        producto.precio_blister = precio_blister
        producto.precio_caja = precio_caja
        producto.unidades_por_blister = unidades_por_blister
        producto.unidades_por_caja = unidades_por_caja
        # Con varios lotes, el stock y los vencimientos se cambian en la pantalla de lotes
        if len(inventario.lotes_con_stock(producto)) <= 1:
            editar_lote_unico(producto, fecha_venc)
        db.session.commit()
        flash('✅ Producto actualizado exitosamente.', 'success')
        return redirect(url_for('productos_lista'))
    return render_template('productos/formulario.html', producto=producto, laboratorios=laboratorios_usados(),
                           num_lotes=len(inventario.lotes_con_stock(producto)))


def editar_lote_unico(producto, fecha_vencimiento):
    """Aplica el stock, lote y vencimiento del formulario a un producto con un solo lote."""
    antes = producto.stock
    codigo = request.form.get('lote', '').strip()
    # Solo la diferencia que escribió el usuario: pudo haber ventas mientras editaba
    visto = request.form.get('stock_visto', type=int, default=antes)
    nuevo = max(0, antes + request.form.get('stock', type=int, default=visto) - visto)  # vacío: no cambia
    if antes == 0 and nuevo > 0:
        inventario.ingresar(producto, nuevo, codigo, fecha_vencimiento)
    else:
        producto.stock = nuevo
        inventario.nivelar(producto)
        for lote in inventario.lotes_con_stock(producto):
            lote.codigo = codigo or None
            lote.fecha_vencimiento = fecha_vencimiento
    producto.lote, producto.fecha_vencimiento = codigo, fecha_vencimiento
    if producto.stock != antes:
        registrar_cambio('Ajuste de stock', f'{producto.nombre}: {antes} → {producto.stock} unidades')


@app.route('/productos/<int:id>/eliminar', methods=['POST'])
@solo_admin
def producto_eliminar(id):
    """Elimina el producto si nunca se usó; si tiene ventas o compras, solo lo desactiva."""
    producto = Producto.query.get_or_404(id)
    if producto.detalles_venta or producto.detalles_compra:
        producto.activo = False
        registrar_cambio('Producto desactivado', producto.nombre)
        aviso = 'Producto desactivado. Sus ventas y compras se conservan.'
    else:
        Lote.query.filter_by(producto_id=id).delete()
        db.session.delete(producto)
        registrar_cambio('Producto eliminado', producto.nombre)
        aviso = 'Producto eliminado correctamente.'
    db.session.commit()
    flash(aviso, 'warning')
    return redirect(url_for('productos_lista'))


@app.route('/productos/<int:id>/activar', methods=['POST'])
@solo_admin
def producto_activar(id):
    producto = Producto.query.get_or_404(id)
    producto.activo = True
    registrar_cambio('Producto activado', producto.nombre)
    db.session.commit()
    flash('✅ Producto activado.', 'success')
    return redirect(url_for('productos_lista'))


@app.route('/productos/<int:id>/lotes', methods=['GET', 'POST'])
@solo_admin
def producto_lotes(id):
    producto = Producto.query.get_or_404(id)
    inventario.nivelar(producto)
    if request.method == 'POST':
        try:
            codigo = request.form.get('codigo', '').strip()[:100] or None
            fecha = leer_fecha(request.form.get('fecha_vencimiento'))
            cantidad = request.form.get('cantidad', type=int)
            if cantidad is None or cantidad < 0:
                raise ValueError('La cantidad debe ser un número entero, cero o mayor.')
        except ValueError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('producto_lotes', id=id))
        lote_id = request.form.get('lote_id', type=int)
        if lote_id:
            lote = Lote.query.filter_by(id=lote_id, producto_id=id).first_or_404()
            antes = f'{lote.cantidad} unidades, {lote.descripcion}'
            visto = request.form.get('cantidad_vista', type=int, default=lote.cantidad)
            lote.cantidad = max(0, lote.cantidad + cantidad - visto)
            lote.codigo, lote.fecha_vencimiento = codigo, fecha
            inventario.sincronizar(producto)
        else:
            antes = 'lote nuevo'
            lote = inventario.ingresar(producto, cantidad, codigo, fecha)
        registrar_cambio('Ajuste de lote', f'{producto.nombre}\nAntes: {antes}\n'
                                           f'Después: {lote.cantidad} unidades, {lote.descripcion}')
        db.session.commit()
        flash('✅ Lote guardado.', 'success')
        return redirect(url_for('producto_lotes', id=id))
    db.session.commit()
    return render_template('productos/lotes.html', producto=producto, lotes=inventario.lotes_con_stock(producto))


# ========================================================
#  VENTAS
# ========================================================
def agregar_lineas(venta, items, previas=None):
    """Agrega los productos a la venta, descuenta sus lotes y devuelve el total sin descuento.

    previas: factores, precios, costos y lotes de la venta antes de editarla, que se conservan.
    Lanza ValueError si algo no es válido; quien llama deshace la transacción.
    """
    previas = previas or {'factores': {}, 'precios': {}, 'costos': {}, 'lotes': {}}
    total = 0
    for item in items:
        producto = db.session.get(Producto, item['producto_id'])
        if not producto:
            raise ValueError(f'Producto ID {item["producto_id"]} no encontrado')
        if not producto.activo and producto.id not in previas['costos']:
            raise ValueError(f'{producto.nombre} está desactivado.')
        cantidad, presentacion = validar_item(item)
        clave = (producto.id, presentacion)
        unidades = cantidad * (previas['factores'].get(clave) or producto.unidades_de(presentacion))
        precio = precio_de_venta(producto, presentacion, item, previas['precios'].get(clave, ()))
        venta.detalles.append(DetalleVenta(
            producto_id=producto.id,
            cantidad=cantidad,
            unidades_descontadas=unidades,
            presentacion=presentacion,
            precio_unitario=precio,
            subtotal=round(cantidad * precio, 2),
            costo_unitario=previas['costos'].get(producto.id, producto.precio_compra),
            lotes=inventario.descontar(producto, unidades, previas['lotes'].get(producto.id))
        ))
        total += venta.detalles[-1].subtotal
    return total


@app.route('/ventas')
@login_required
def ventas_lista():
    fecha_filtro = request.args.get('fecha')
    consulta = Venta.query.options(selectinload(Venta.detalles)).order_by(Venta.fecha.desc())
    if not current_user.is_admin:
        consulta = consulta.filter(Venta.usuario_id == current_user.id)
    if fecha_filtro:
        try:
            fecha_obj = datetime.strptime(fecha_filtro, '%Y-%m-%d').date()
            inicio_dia = datetime.combine(fecha_obj, datetime.min.time())
            fin_dia = datetime.combine(fecha_obj, datetime.max.time())
            ventas = consulta.filter(Venta.fecha.between(inicio_dia, fin_dia)).all()
        except ValueError:
            ventas = consulta.all()
    else:
        ventas = consulta.all()
        
    total_efectivo = 0.0
    total_yape = 0.0
    total_tarjeta = 0.0

    for v in ventas:
        metodo = v.metodo_pago or 'Efectivo'
        if metodo == 'Yape':
            total_yape += v.total
        elif metodo == 'Tarjeta':
            total_tarjeta += v.total
        else:
            total_efectivo += v.total
            
    return render_template('ventas/lista.html', 
                           ventas=ventas, 
                           fecha_filtro=fecha_filtro,
                           total_efectivo=total_efectivo,
                           total_yape=total_yape,
                           total_tarjeta=total_tarjeta)


@app.route('/ventas/nueva', methods=['GET', 'POST'])
@login_required
def venta_nueva():
    turno = turno_abierto()
    if not turno and not current_user.is_admin:
        aviso = 'Abre tu caja antes de registrar ventas.'
        if request.method == 'POST':
            return jsonify({'error': aviso}), 400
        flash(aviso, 'warning')
        return redirect(url_for('caja'))

    if request.method == 'POST':
        data = request.get_json()
        if not data or not data.get('items'):
            return jsonify({'error': 'No se recibieron productos'}), 400

        try:
            descuento = leer_descuento(data)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400

        venta = Venta(
            cliente=data.get('cliente', 'Cliente General'),
            total=0,
            descuento=descuento,
            metodo_pago=data.get('metodo_pago', 'Efectivo'),
            usuario_id=current_user.id,
            turno_id=turno.id if turno else None
        )
        db.session.add(venta)
        db.session.flush()

        try:
            total_venta = agregar_lineas(venta, data['items'])
        except ValueError as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 400

        total_final = round(total_venta * (1 - venta.descuento / 100), 2)
        venta.total = total_final
        db.session.commit()
        return jsonify({'success': True, 'venta_id': venta.id, 'total': total_final})

    productos = Producto.query.filter(Producto.activo, Producto.stock > 0).order_by(Producto.nombre).all()
    return render_template('ventas/nueva.html', productos=productos, vencidas=inventario.vencidas_por_producto(),
                           descuento_max=100 if current_user.is_admin else current_user.descuento_max)


@app.route('/ventas/<int:id>/editar', methods=['GET', 'POST'])
@login_required
def venta_editar(id):
    venta = obtener_venta(id)
    if not puede_editar_venta(venta):
        aviso = 'Esta venta es de una caja ya cerrada. Pide al administrador que la corrija.'
        if request.method == 'POST':
            return jsonify({'error': aviso}), 403
        flash(aviso, 'warning')
        return redirect(url_for('venta_detalle', id=id))

    # Las líneas ya vendidas conservan las unidades con las que se registraron,
    # aunque después se haya cambiado la configuración del producto.
    factores_venta = {(d.producto_id, d.presentacion or 'Unidad'): d.unidades_por_presentacion
                      for d in venta.detalles}
    if request.method == 'POST':
        data = request.get_json()
        if not data or not data.get('items'):
            return jsonify({'error': 'No se recibieron productos'}), 400

        try:
            descuento = leer_descuento(data, permitido=venta.descuento)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        antes = describir_venta(venta)

        # Devolver a sus lotes lo vendido y quitar los detalles anteriores
        previas = {'factores': factores_venta, 'precios': {}, 'costos': {}, 'lotes': {}}
        for d in venta.detalles:
            previas['precios'].setdefault((d.producto_id, d.presentacion or 'Unidad'), []).append(d.precio_unitario)
            previas['costos'][d.producto_id] = d.costo_unitario
            propias = previas['lotes'].setdefault(d.producto_id, {})
            for lote_id, unidades in inventario.devolver(d).items():
                propias[lote_id] = propias.get(lote_id, 0) + unidades
        venta.detalles.clear()
        db.session.flush()

        # Actualizar datos de venta y crear nuevos detalles
        venta.cliente = data.get('cliente', 'Cliente General')
        venta.descuento = descuento
        venta.metodo_pago = data.get('metodo_pago', 'Efectivo')

        try:
            total_venta = agregar_lineas(venta, data['items'], previas)
        except ValueError as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 400

        total_final = round(total_venta * (1 - venta.descuento / 100), 2)
        venta.total = total_final
        db.session.flush()
        despues = describir_venta(venta)
        if despues != antes:
            registrar_cambio('Venta editada', f'Venta #{venta.id}\nAntes: {antes}\nDespués: {despues}')
        db.session.commit()
        return jsonify({'success': True, 'venta_id': venta.id, 'total': total_final})

    productos = Producto.query.filter(Producto.activo, Producto.stock > 0).order_by(Producto.nombre).all()
    # Para la vista GET, necesitamos el estado actual del carrito.
    # Lo que ya está en esta venta vuelve a estar disponible mientras se edita.
    vencidas = inventario.vencidas_por_producto()
    unidades_en_venta = {}
    for d in venta.detalles:
        unidades_en_venta[d.producto_id] = unidades_en_venta.get(d.producto_id, 0) + d.unidades_descontadas

    carrito_actual = [{
        'id': d.producto_id,
        'nombre': d.producto.nombre,
        'precio': d.precio_unitario,
        'cantidad': d.cantidad,
        'presentacion': d.presentacion or 'Unidad',
        'unidades': d.unidades_por_presentacion,
        'stock': d.producto.stock - vencidas.get(d.producto_id, 0) + unidades_en_venta[d.producto_id]
    } for d in venta.detalles]

    return render_template('ventas/editar.html', venta=venta, productos=productos, carrito_actual=carrito_actual,
                           vencidas=vencidas, unidades_en_venta=unidades_en_venta, factores_venta=factores_venta,
                           descuento_max=100 if current_user.is_admin else max(current_user.descuento_max, venta.descuento))

@app.route('/ventas/<int:id>/eliminar', methods=['POST'])
@login_required
def venta_eliminar(id):
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('ventas_lista'))
        
    venta = Venta.query.get_or_404(id)
    try:
        registrar_cambio('Venta eliminada', f'Venta #{venta.id} del {venta.fecha:%d/%m/%Y %H:%M}\n{describir_venta(venta)}')

        for detalle in venta.detalles:
            inventario.devolver(detalle)

        # Eliminar venta
        db.session.delete(venta)
        db.session.commit()
        flash('Venta eliminada correctamente y stock restaurado.', 'success')
    except Exception as e:
        db.session.rollback()
        flash('Error al eliminar la venta: ' + str(e), 'danger')
    return redirect(url_for('ventas_lista'))

@app.route('/ventas/<int:id>')
@login_required
def venta_detalle(id):
    venta = obtener_venta(id)
    return render_template('ventas/detalle.html', venta=venta)

@app.route('/ventas/<int:id>/imprimir_boleta')
@login_required
def venta_imprimir_boleta(id):
    venta = obtener_venta(id)
    return render_template('ventas/boleta.html', venta=venta)

@app.route('/ventas/<int:id>/imprimir_factura')
@login_required
def venta_imprimir_factura(id):
    venta = obtener_venta(id)
    return render_template('ventas/factura.html', venta=venta)

@app.route('/ventas/exportar')
@login_required
def ventas_exportar():
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('dashboard'))

    ventas = Venta.query.order_by(Venta.fecha.desc()).all()
    
    data = []
    for v in ventas:
        for d in v.detalles:
            data.append({
                'ID Venta': v.id,
                'Fecha': v.fecha.strftime('%Y-%m-%d %H:%M:%S'),
                'Cliente': v.cliente,
                'Producto ID': d.producto_id,
                'Producto': d.producto.nombre,
                'Presentación': d.presentacion or 'Unidad',
                'Cantidad': d.cantidad,
                'Unidades': d.unidades_descontadas or d.cantidad,
                'Precio Unitario': d.precio_unitario,
                'Subtotal': d.subtotal,
                'Total Venta': v.total
            })

    if not data:
        flash('No hay ventas para exportar.', 'warning')
        return redirect(url_for('ventas_lista'))

    df = pd.DataFrame(data)
    
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Ventas')
        
        # Ajustar el ancho de las columnas
        worksheet = writer.sheets['Ventas']
        for idx, col in enumerate(df.columns):
            max_len = max(
                df[col].astype(str).map(len).max(),
                len(str(col))
            ) + 2
            worksheet.column_dimensions[chr(65 + idx)].width = max_len

    output.seek(0)
    
    return send_file(
        output,
        as_attachment=True,
        download_name=f'ventas_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/productos/exportar_stock_bajo')
@login_required
def exportar_stock_bajo():
    productos = Producto.query.filter(Producto.activo, Producto.stock <= Producto.stock_minimo, Producto.stock > 0).order_by(Producto.nombre).all()
    
    data = []
    for p in productos:
        data.append({
            'Producto': p.nombre,
            'Categoría': p.categoria,
            'Stock Actual': p.stock,
            'Stock Mínimo': p.stock_minimo,
            **({'Precio Compra': p.precio_compra} if current_user.is_admin else {}),
            'Precio Venta': p.precio_venta,
            'Código Barras': p.codigo_barras or '',
            'Lote': p.lote or ''
        })
    
    if not data:
        flash('No hay productos con stock bajo para exportar.', 'warning')
        return redirect(url_for('dashboard'))
    
    df = pd.DataFrame(data)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Stock Bajo')
        worksheet = writer.sheets['Stock Bajo']
        for idx, col in enumerate(df.columns):
            max_len = max(df[col].astype(str).map(len).max(), len(str(col))) + 2
            worksheet.column_dimensions[chr(65 + idx)].width = max_len
    output.seek(0)
    
    return send_file(
        output,
        as_attachment=True,
        download_name=f'productos_stock_bajo_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/productos/exportar_sin_stock')
@login_required
def exportar_sin_stock():
    productos = Producto.query.filter(Producto.activo, Producto.stock == 0).order_by(Producto.nombre).all()
    
    data = []
    for p in productos:
        data.append({
            'Producto': p.nombre,
            'Categoría': p.categoria,
            'Stock Actual': 0,
            'Stock Mínimo': p.stock_minimo,
            **({'Precio Compra': p.precio_compra} if current_user.is_admin else {}),
            'Precio Venta': p.precio_venta,
            'Código Barras': p.codigo_barras or '',
            'Lote': p.lote or ''
        })
    
    if not data:
        flash('No hay productos sin stock para exportar.', 'warning')
        return redirect(url_for('dashboard'))
    
    df = pd.DataFrame(data)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Sin Stock')
        worksheet = writer.sheets['Sin Stock']
        for idx, col in enumerate(df.columns):
            max_len = max(df[col].astype(str).map(len).max(), len(str(col))) + 2
            worksheet.column_dimensions[chr(65 + idx)].width = max_len
    output.seek(0)
    
    return send_file(
        output,
        as_attachment=True,
        download_name=f'productos_sin_stock_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


# ========================================================
#  CAJA (TURNOS)
# ========================================================
def resumen_turnos(turnos):
    """Ventas, totales por método de pago, efectivo esperado y ganancia de cada turno, por id."""
    resumen = {t.id: {'num_ventas': 0, 'total': 0.0, 'costo': 0.0,
                      'salidas': sum(x.monto for x in t.salidas), 'Efectivo': 0.0, 'Yape': 0.0, 'Tarjeta': 0.0} for t in turnos}
    ids = list(resumen)
    por_metodo = db.session.query(
        Venta.turno_id, Venta.metodo_pago, func.count(Venta.id), func.sum(Venta.total)
    ).filter(Venta.turno_id.in_(ids)).group_by(Venta.turno_id, Venta.metodo_pago)
    for turno_id, metodo, num, total in por_metodo:
        r = resumen[turno_id]
        r['num_ventas'] += num
        r['total'] += total
        r[metodo if metodo in ('Yape', 'Tarjeta') else 'Efectivo'] += total
    costos = db.session.query(
        Venta.turno_id, func.sum(COSTO_VENDIDO)
    ).select_from(DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id
    ).join(Producto, DetalleVenta.producto_id == Producto.id
    ).filter(Venta.turno_id.in_(ids)).group_by(Venta.turno_id)
    for turno_id, costo in costos:
        resumen[turno_id]['costo'] = costo
    for t in turnos:
        r = resumen[t.id]
        r['ganancia'] = r['total'] - r['costo']
        r['esperado'] = t.monto_inicial + r['Efectivo'] - r['salidas']
        r['diferencia'] = None if t.monto_contado is None else round(t.monto_contado - r['esperado'], 2)
    return resumen


@app.route('/caja')
@login_required
def caja():
    consulta = Turno.query.order_by(Turno.abierto_en.desc(), Turno.id.desc())
    if not current_user.is_admin:
        consulta = consulta.filter_by(usuario_id=current_user.id)
    turnos = consulta.limit(60).all()
    actual = turno_abierto()
    todos = turnos if actual is None or actual in turnos else turnos + [actual]
    return render_template('caja.html', actual=actual, turnos=turnos, resumen=resumen_turnos(todos))


@app.route('/caja/abrir', methods=['POST'])
@login_required
def caja_abrir():
    if turno_abierto():
        flash('Ya tienes una caja abierta.', 'warning')
        return redirect(url_for('caja'))
    try:
        monto = leer_monto('monto_inicial') or 0.0
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('caja'))
    db.session.add(Turno(usuario_id=current_user.id, monto_inicial=monto))
    db.session.commit()
    flash('✅ Caja abierta. Ya puedes registrar ventas.', 'success')
    return redirect(url_for('caja'))


@app.route('/caja/<int:id>/cerrar', methods=['POST'])
@login_required
def caja_cerrar(id):
    turno = Turno.query.get_or_404(id)
    # El administrador puede cerrar la caja que otro usuario dejó abierta
    if turno.usuario_id != current_user.id and not current_user.is_admin:
        abort(404)
    if turno.cerrado_en:
        flash('Esa caja ya estaba cerrada.', 'warning')
        return redirect(url_for('caja'))
    try:
        turno.monto_contado = leer_monto('monto_contado')
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('caja'))
    turno.cerrado_en = datetime.now()
    db.session.commit()
    flash('✅ Caja cerrada.', 'success')
    return redirect(url_for('caja'))


@app.route('/caja/salida', methods=['POST'])
@login_required
def caja_salida():
    turno = turno_abierto()
    motivo = (request.form.get('motivo') or '').strip()
    try:
        if not turno:
            raise ValueError('Abre tu caja antes de anotar una salida.')
        monto = leer_monto('monto')
        if not monto:
            raise ValueError('Escribe un monto mayor que cero.')
        if not motivo:
            raise ValueError('Escribe el motivo de la salida.')
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('caja'))
    db.session.add(SalidaCaja(turno_id=turno.id, monto=monto, motivo=motivo[:200]))
    db.session.commit()
    flash('✅ Salida anotada.', 'success')
    return redirect(url_for('caja'))


@app.route('/caja/salida/<int:id>/anular', methods=['POST'])
@login_required
def caja_salida_anular(id):
    salida = SalidaCaja.query.get_or_404(id)
    if salida.turno.usuario_id != current_user.id:
        abort(404)
    if salida.turno.cerrado_en:
        flash('La caja ya está cerrada.', 'warning')
        return redirect(url_for('caja'))
    registrar_cambio('Salida de caja anulada', f'S/.{salida.monto:.2f}: {salida.motivo}')
    db.session.delete(salida)
    db.session.commit()
    flash('Salida anulada.', 'success')
    return redirect(url_for('caja'))


# ========================================================
#  COMPRAS
# ========================================================
@app.route('/compras')
@solo_admin
def compras_lista():
    todas = Compra.query.options(selectinload(Compra.detalles), selectinload(Compra.pagos)).order_by(Compra.fecha.desc())
    deudas = {}
    for c in todas.filter(Compra.credito, Compra.anulada.is_(False)):
        if c.saldo > 0:
            nombre = (c.proveedor or 'Proveedor General').strip()
            total, vence = deudas.get(nombre, (0.0, None))
            deudas[nombre] = (total + c.saldo, min(filter(None, (vence, c.vence_pago)), default=None))

    filtros = {k: request.args.get(k, '').strip() for k in ('buscar', 'desde', 'hasta', 'estado')}
    consulta = todas
    if filtros['buscar']:
        texto = f"%{filtros['buscar']}%"
        consulta = consulta.filter(or_(
            Compra.proveedor.ilike(texto), Compra.documento.ilike(texto),
            Compra.detalles.any(DetalleCompra.producto.has(Producto.nombre.ilike(texto)))))
    try:
        desde, hasta = leer_fecha(filtros['desde']), leer_fecha(filtros['hasta'])
    except ValueError as e:
        flash(str(e), 'danger')
        desde = hasta = None
    if desde:
        consulta = consulta.filter(Compra.fecha >= datetime.combine(desde, datetime.min.time()))
    if hasta:
        consulta = consulta.filter(Compra.fecha <= datetime.combine(hasta, datetime.max.time()))
    compras = consulta.all()
    if filtros['estado'] == 'debe':
        compras = [c for c in compras if c.saldo > 0]
    return render_template('compras/lista.html', compras=compras, hoy=date.today(), filtros=filtros,
                           total=sum(c.total for c in compras if not c.anulada),
                           deudas=sorted(deudas.items(), key=lambda d: -d[1][0]))


def proveedores_usados():
    return [p for p, in db.session.query(Compra.proveedor).distinct().order_by(Compra.proveedor) if p]


def leer_proveedor(texto):
    """Nombre del proveedor; si ya existe con otras mayúsculas o espacios, usa el registrado."""
    nombre = ' '.join((texto or '').split())[:200] or 'Proveedor General'
    return next((p for p in proveedores_usados() if ' '.join(p.split()).casefold() == nombre.casefold()), nombre)


def leer_documento(texto, proveedor, compra_id=None):
    """N° de factura o boleta del proveedor. Avisa si esa compra ya se registró."""
    documento = ' '.join((texto or '').split()).upper()[:50] or None
    if documento and proveedor != 'Proveedor General':
        repetida = Compra.query.filter(Compra.documento == documento, Compra.proveedor == proveedor,
                                       Compra.anulada.is_(False), Compra.id != (compra_id or 0)).first()
        if repetida:
            raise ValueError(f'Ya registraste el documento {documento} de {proveedor} en la compra #{repetida.id}.')
    return documento


def leer_precio(valor):
    try:
        precio = float(valor)
    except (TypeError, ValueError):
        precio = -1
    if not math.isfinite(precio) or precio < 0:
        raise ValueError('El precio debe ser un número, cero o mayor.')
    return precio


@app.route('/compras/nueva', methods=['GET', 'POST'])
@solo_admin
def compra_nueva():
    if request.method == 'POST':
        data = request.get_json()
        if not data or not data.get('items'):
            return jsonify({'error': 'No se recibieron productos'}), 400
        try:
            compra = registrar_compra(data)
        except ValueError as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 400
        db.session.commit()
        return jsonify({'success': True, 'compra_id': compra.id, 'total': compra.total})

    productos = Producto.query.filter_by(activo=True).order_by(Producto.nombre).all()
    return render_template('compras/nueva.html', productos=productos, hoy=date.today(), proveedores=proveedores_usados())


def registrar_compra(data):
    credito = bool(data.get('credito'))
    proveedor = leer_proveedor(data.get('proveedor'))
    compra = Compra(
        proveedor=proveedor,
        documento=leer_documento(data.get('documento'), proveedor),
        total=0,
        credito=credito,
        vence_pago=leer_fecha(data.get('vence_pago')) if credito else None
    )
    db.session.add(compra)
    costos = {}
    for item in data['items']:
        producto = db.session.get(Producto, item['producto_id'])
        if not producto or not producto.activo:
            raise ValueError(f'Producto ID {item["producto_id"]} no encontrado')
        cantidad, presentacion = validar_item(item)
        factor = producto.unidades_de(presentacion)

        # precio_compra se guarda por unidad; el precio de la línea es por presentación
        precio = leer_precio(item.get('precio_unitario', producto.precio_compra * factor))
        detalle = DetalleCompra(
            producto_id=producto.id,
            cantidad=cantidad,
            presentacion=presentacion,
            unidades_ingresadas=cantidad * factor,
            precio_unitario=precio,
            subtotal=round(cantidad * precio, 2)
        )
        compra.detalles.append(detalle)
        db.session.flush()
        inventario.ingresar(producto, detalle.unidades_ingresadas, (item.get('lote') or '').strip()[:100],
                            leer_fecha(item.get('fecha_vencimiento')), detalle.id)
        # Las bonificaciones (precio cero) no cambian el costo
        if data.get('actualizar_costos', True) and precio > 0:
            costos[producto] = precio / factor
            detalle.costo_anterior = producto.precio_compra
        compra.total = round(compra.total + detalle.subtotal, 2)
    for producto, costo in costos.items():
        cambiar_costo(producto, costo, corregir_ventas=producto.costo_por_revisar)
    return compra


@app.route('/compras/<int:id>')
@solo_admin
def compra_detalle(id):
    if request.args.get('registrada') == '1':
        flash('✅ Compra registrada. El stock ya está actualizado.', 'success')
    return render_template('compras/detalle.html', compra=Compra.query.get_or_404(id), proveedores=proveedores_usados())


@app.route('/compras/<int:id>/<accion>', methods=['POST'])
@solo_admin
def compra_accion(id, accion):
    compra = Compra.query.get_or_404(id)
    acciones = {'corregir': corregir_compra, 'anular': anular_compra, 'pagar': pagar_compra}
    if accion not in acciones:
        abort(404)
    try:
        if compra.anulada:
            raise ValueError('Esta compra está anulada.')
        aviso = acciones[accion](compra)
    except ValueError as e:
        db.session.rollback()
        flash(str(e), 'danger')
    else:
        db.session.commit()
        flash(aviso, 'success')
    return redirect(url_for('compra_detalle', id=id))


def describir_compra(compra):
    lineas = [f"{d.cantidad} {d.presentacion or 'Unidad'} {d.producto.nombre} a S/.{d.precio_unitario:.2f}"
              + (f', {d.lote.descripcion}' if d.lote else '') for d in compra.detalles]
    return (f"S/.{compra.total:.2f}, {compra.proveedor}{', ' + compra.documento if compra.documento else ''}, {'al crédito' if compra.credito else 'pagada'}: "
            + '; '.join(lineas))


def quitar_linea(compra, detalle):
    """Saca del stock lo que ingresó una línea. Lanza ValueError si ya se usó parte."""
    producto = detalle.producto
    inventario.nivelar(producto)
    if detalle.lote.cantidad < detalle.unidades_ingresadas:
        raise ValueError(f'No se puede quitar {producto.nombre}: ya se usaron unidades de ese lote.')
    detalle.lote.cantidad -= detalle.unidades_ingresadas
    inventario.sincronizar(producto)
    if detalle.costo_anterior is not None:  # vuelve el costo que tenía antes de esta compra
        corregir_costo(producto, detalle.costo_unidad, detalle.costo_anterior, compra.fecha)


def corregir_compra(compra):
    antes = describir_compra(compra)
    for d in list(compra.detalles):
        producto = d.producto
        factor = (d.unidades_ingresadas or d.cantidad) / d.cantidad
        precio = leer_precio(request.form.get(f'precio_{d.id}'))
        if d.lote:  # las compras anteriores a los lotes solo corrigen el precio
            cantidad = request.form.get(f'cantidad_{d.id}', type=int)
            if cantidad is None or cantidad < 0:
                raise ValueError('La cantidad debe ser un número entero, cero o mayor.')
            if cantidad == 0:
                quitar_linea(compra, d)
                d.lote.detalle_compra_id = None
                compra.detalles.remove(d)
                continue
            inventario.nivelar(producto)
            unidades = round(cantidad * factor)
            d.lote.cantidad += unidades - d.unidades_ingresadas
            if d.lote.cantidad < 0:
                raise ValueError(f'No se puede bajar la cantidad de {producto.nombre}: '
                                 'ya se vendieron unidades de ese lote.')
            d.cantidad, d.unidades_ingresadas = cantidad, unidades
            d.lote.codigo = request.form.get(f'lote_{d.id}', '').strip()[:100] or None
            d.lote.fecha_vencimiento = leer_fecha(request.form.get(f'vence_{d.id}'))
            inventario.sincronizar(producto)
        if precio > 0 and abs(precio - d.precio_unitario) > 0.00001 and d.costo_anterior is not None:
            corregir_costo(producto, d.precio_unitario / factor, precio / factor, compra.fecha)
        d.precio_unitario = precio
        d.subtotal = round(d.cantidad * precio, 2)
    if not compra.detalles:
        raise ValueError('La compra quedaría sin productos. Usa "Anular compra".')
    compra.proveedor = leer_proveedor(request.form.get('proveedor'))
    compra.documento = leer_documento(request.form.get('documento'), compra.proveedor, compra.id)
    compra.credito = request.form.get('credito') == '1'
    compra.vence_pago = leer_fecha(request.form.get('vence_pago')) if compra.credito else None
    compra.total = round(sum(d.subtotal for d in compra.detalles), 2)
    if compra.pagos and (not compra.credito or compra.total < compra.pagado):
        raise ValueError(f'Esta compra ya tiene pagos por S/.{compra.pagado:.2f}. Anula primero los pagos que sobren.')
    despues = describir_compra(compra)
    if despues != antes:
        registrar_cambio('Compra corregida', f'Compra #{compra.id}\nAntes: {antes}\nDespués: {despues}')
    return '✅ Compra corregida.'


def anular_compra(compra):
    if compra.pagos:
        raise ValueError('Esta compra tiene pagos. Anúlalos primero.')
    for d in compra.detalles:
        if not d.lote:
            raise ValueError('Esta compra es anterior a los lotes y no se puede anular. Ajusta el stock en cada producto.')
        quitar_linea(compra, d)
    compra.anulada = True
    registrar_cambio('Compra anulada', f'Compra #{compra.id}\n{describir_compra(compra)}')
    return 'Compra anulada: se descontó su stock y se deshizo el cambio de costo de sus productos.'


def pagar_compra(compra):
    monto = leer_monto('monto')
    if not monto:
        raise ValueError('Escribe un monto mayor que cero.')
    if monto > compra.saldo:
        raise ValueError(f'El pago supera lo que se debe (S/.{compra.saldo:.2f}).')
    compra.pagos.append(PagoCompra(monto=monto))
    return '✅ Pago registrado.'


@app.route('/compras/pagos/<int:id>/anular', methods=['POST'])
@solo_admin
def compra_pago_anular(id):
    pago = PagoCompra.query.get_or_404(id)
    compra_id = pago.compra_id
    registrar_cambio('Pago a proveedor anulado', f'Compra #{compra_id}, {pago.compra.proveedor}: S/.{pago.monto:.2f}')
    db.session.delete(pago)
    db.session.commit()
    flash('Pago anulado.', 'success')
    return redirect(url_for('compra_detalle', id=compra_id))


# ========================================================
#  REPOSICIÓN
# ========================================================
def calcular_reposicion(dias, cobertura):
    """Qué comprar para cubrir los próximos días, según lo vendido en los últimos."""
    desde = datetime.now() - timedelta(days=dias)
    vendidas = dict(db.session.query(DetalleVenta.producto_id, func.sum(UNIDADES_VENDIDAS)).select_from(
        DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id).filter(
        Venta.fecha >= desde).group_by(DetalleVenta.producto_id).all())
    proveedores = dict(db.session.query(DetalleCompra.producto_id, Compra.proveedor).select_from(
        DetalleCompra).join(Compra, DetalleCompra.compra_id == Compra.id).filter(
        Compra.anulada.is_(False)).order_by(Compra.fecha).all())  # queda el de la última compra
    vencidas = inventario.vencidas_por_producto()
    lista = []
    for p in Producto.query.filter_by(activo=True):
        vendido = int(vendidas.get(p.id, 0))
        disponible = p.stock - vencidas.get(p.id, 0)
        sugerido = math.ceil(vendido * cobertura / dias + p.stock_minimo - disponible)
        if sugerido <= 0 or (not vendido and disponible > p.stock_minimo):
            continue
        usa_cajas = p.categoria == 'Medicamentos' and (p.precio_caja or 0) > 0 and p.unidades_por_caja > 1
        lista.append({
            'producto': p, 'vendido': vendido, 'disponible': disponible, 'sugerido': sugerido,
            'dias_restantes': math.floor(disponible * dias / vendido) if vendido else None,
            'cajas': math.ceil(sugerido / p.unidades_por_caja) if usa_cajas else None,
            'costo': sugerido * p.precio_compra, 'proveedor': proveedores.get(p.id) or '',
        })
    # Primero lo que se vende y se acaba antes
    return sorted(lista, key=lambda r: (r['dias_restantes'] is None, r['dias_restantes'], -r['vendido'], r['producto'].nombre))


@app.route('/reposicion')
@solo_admin
def reposicion():
    dias = min(max(request.args.get('dias', type=int, default=30), 1), 365)
    cobertura = min(max(request.args.get('cobertura', type=int, default=30), 1), 365)
    lista = calcular_reposicion(dias, cobertura)
    if request.args.get('excel') != '1' or not lista:
        return render_template('reposicion.html', lista=lista, dias=dias, cobertura=cobertura)
    salida = BytesIO()
    pd.DataFrame([{
        'Producto': r['producto'].nombre, 'Último proveedor': r['proveedor'], 'Disponible': r['disponible'],
        f'Vendido en {dias} días': r['vendido'], 'Comprar (unidades)': r['sugerido'],
        'Cajas aprox.': r['cajas'], 'Costo aprox. (S/.)': round(r['costo'], 2)
    } for r in lista]).to_excel(salida, index=False, sheet_name='Reposición')
    salida.seek(0)
    return send_file(salida, as_attachment=True, download_name=f'reposicion_{date.today():%Y%m%d}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ========================================================
#  RESPALDOS
# ========================================================
ultimo_respaldo = None


def ruta_sqlite():
    return db.engine.url.database if db.engine.dialect.name == 'sqlite' else None


@app.before_request
def respaldo_diario():
    """Con la primera visita del día guarda una copia; así no depende de tareas programadas."""
    global ultimo_respaldo
    if ultimo_respaldo == date.today() or request.endpoint == 'static' or not ruta_sqlite():
        return
    ultimo_respaldo = date.today()
    try:
        respaldos.crear_diario(ruta_sqlite())
    except Exception:
        # Un fallo del respaldo (p. ej. disco lleno) no debe impedir vender
        app.logger.exception('No se pudo crear el respaldo diario')


@app.route('/respaldos', methods=['GET', 'POST'])
@solo_admin
def respaldos_lista():
    ruta = ruta_sqlite()
    if request.method == 'POST' and ruta:
        try:
            respaldos.crear_manual(ruta)
            flash('✅ Respaldo creado.', 'success')
        except Exception:
            app.logger.exception('No se pudo crear el respaldo')
            flash('No se pudo crear el respaldo. Revisa el espacio del servidor.', 'danger')
        return redirect(url_for('respaldos_lista'))
    copias = []
    for nombre in respaldos.listar(ruta) if ruta else []:
        datos = os.stat(os.path.join(respaldos.carpeta(ruta), nombre))
        copias.append({'nombre': nombre, 'fecha': datetime.fromtimestamp(datos.st_mtime), 'mb': datos.st_size / 1048576})
    return render_template('respaldos.html', copias=copias, disponible=bool(ruta))


@app.route('/respaldos/<nombre>')
@solo_admin
def respaldo_descargar(nombre):
    ruta = ruta_sqlite()
    if not ruta or nombre not in respaldos.listar(ruta):
        abort(404)
    return send_file(os.path.join(respaldos.carpeta(ruta), nombre), as_attachment=True)


# ========================================================
#  REPORTES
# ========================================================
@app.route('/reportes')
@login_required
def reportes():
    if not current_user.is_admin:
        flash('No tienes permisos para realizar esta acción.', 'danger')
        return redirect(url_for('dashboard'))

    return render_template('reportes/reportes.html')


@app.route('/api/reportes/<tipo>')
@login_required
def api_reportes(tipo):
    if not current_user.is_admin:
        return jsonify({'error': 'No tienes permisos para ver los reportes'}), 403

    hoy = datetime.now().date()

    if tipo == 'diario':
        # Ventas por hora del día actual
        inicio = datetime.combine(hoy, datetime.min.time())
        fin = datetime.combine(hoy, datetime.max.time())
        ventas = Venta.query.filter(Venta.fecha.between(inicio, fin)).all()

        datos_por_hora = {}
        costo_por_hora = {}
        for v in ventas:
            hora = v.fecha.strftime('%H:00')
            datos_por_hora[hora] = datos_por_hora.get(hora, 0) + v.total
            for d in v.detalles:
                costo = costo_detalle(d)
                costo_por_hora[hora] = costo_por_hora.get(hora, 0) + costo

        labels = [f'{h:02d}:00' for h in range(24)]
        valores = [datos_por_hora.get(l, 0) for l in labels]
        valores_ganancia = [round(datos_por_hora.get(l, 0) - costo_por_hora.get(l, 0), 2) for l in labels]

        total = sum(valores)
        num_ventas = len(ventas)

    elif tipo == 'semanal':
        # Ventas por día de la semana actual
        inicio_semana = hoy - timedelta(days=hoy.weekday())
        labels = []
        valores = []
        valores_ganancia = []
        dias_nombre = ['Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb', 'Dom']

        for i in range(7):
            dia = inicio_semana + timedelta(days=i)
            inicio = datetime.combine(dia, datetime.min.time())
            fin = datetime.combine(dia, datetime.max.time())
            total_dia = db.session.query(func.coalesce(func.sum(Venta.total), 0)).filter(
                Venta.fecha.between(inicio, fin)
            ).scalar()
            costo_dia = db.session.query(
                func.coalesce(func.sum(COSTO_VENDIDO), 0)
            ).select_from(DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id
            ).join(Producto, DetalleVenta.producto_id == Producto.id
            ).filter(Venta.fecha.between(inicio, fin)).scalar()
            labels.append(f'{dias_nombre[i]} {dia.strftime("%d/%m")}')
            valores.append(float(total_dia))
            valores_ganancia.append(round(float(total_dia) - float(costo_dia), 2))

        total = sum(valores)
        num_ventas = Venta.query.filter(
            Venta.fecha >= datetime.combine(inicio_semana, datetime.min.time())
        ).count()

    elif tipo == 'mensual':
        # Acepta mes y anio como parámetros opcionales (?mes=5&anio=2026)
        mes_param = request.args.get('mes', type=int, default=hoy.month)
        anio_param = request.args.get('anio', type=int, default=hoy.year)
        try:
            inicio_mes = hoy.replace(year=anio_param, month=mes_param, day=1)
        except ValueError:
            inicio_mes = hoy.replace(day=1)
        if inicio_mes.month == 12:
            fin_mes = inicio_mes.replace(year=inicio_mes.year + 1, month=1, day=1) - timedelta(days=1)
        else:
            fin_mes = inicio_mes.replace(month=inicio_mes.month + 1, day=1) - timedelta(days=1)

        labels = []
        valores = []
        valores_ganancia = []
        dia_actual = inicio_mes
        while dia_actual <= fin_mes:
            inicio = datetime.combine(dia_actual, datetime.min.time())
            fin = datetime.combine(dia_actual, datetime.max.time())
            total_dia = db.session.query(func.coalesce(func.sum(Venta.total), 0)).filter(
                Venta.fecha.between(inicio, fin)
            ).scalar()
            costo_dia = db.session.query(
                func.coalesce(func.sum(COSTO_VENDIDO), 0)
            ).select_from(DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id
            ).join(Producto, DetalleVenta.producto_id == Producto.id
            ).filter(Venta.fecha.between(inicio, fin)).scalar()
            labels.append(dia_actual.strftime('%d'))
            valores.append(float(total_dia))
            valores_ganancia.append(round(float(total_dia) - float(costo_dia), 2))
            dia_actual += timedelta(days=1)

        total = sum(valores)
        num_ventas = Venta.query.filter(
            Venta.fecha >= datetime.combine(inicio_mes, datetime.min.time()),
            Venta.fecha <= datetime.combine(fin_mes, datetime.max.time())
        ).count()

    elif tipo == 'anual':
        # Ventas por mes del año actual
        meses = ['Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun',
                 'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic']
        labels = meses
        valores = []
        valores_ganancia = []

        for m in range(1, 13):
            total_mes = db.session.query(func.coalesce(func.sum(Venta.total), 0)).filter(
                extract('year', Venta.fecha) == hoy.year,
                extract('month', Venta.fecha) == m
            ).scalar()
            costo_mes = db.session.query(
                func.coalesce(func.sum(COSTO_VENDIDO), 0)
            ).select_from(DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id
            ).join(Producto, DetalleVenta.producto_id == Producto.id
            ).filter(
                extract('year', Venta.fecha) == hoy.year,
                extract('month', Venta.fecha) == m
            ).scalar()
            valores.append(float(total_mes))
            valores_ganancia.append(round(float(total_mes) - float(costo_mes), 2))

        total = sum(valores)
        num_ventas = Venta.query.filter(
            extract('year', Venta.fecha) == hoy.year
        ).count()

    else:
        return jsonify({'error': 'Tipo de reporte no válido'}), 400

    # Top 5 productos más vendidos en el período
    top_productos = []
    if tipo == 'diario':
        inicio_periodo = datetime.combine(hoy, datetime.min.time())
        fin_periodo = datetime.combine(hoy, datetime.max.time())
    elif tipo == 'semanal':
        inicio_periodo = datetime.combine(inicio_semana, datetime.min.time())
        fin_periodo = datetime.combine(inicio_semana + timedelta(days=6), datetime.max.time())
    elif tipo == 'mensual':
        inicio_periodo = datetime.combine(inicio_mes, datetime.min.time())
        fin_periodo = datetime.combine(fin_mes, datetime.max.time())
    else:
        inicio_periodo = datetime.combine(hoy.replace(month=1, day=1), datetime.min.time())
        fin_periodo = datetime.combine(hoy.replace(month=12, day=31), datetime.max.time())

    top_query = db.session.query(
        Producto.nombre,
        func.sum(UNIDADES_VENDIDAS).label('total_cantidad'),
        func.sum(DetalleVenta.subtotal).label('total_ingreso')
    ).join(DetalleVenta, Producto.id == DetalleVenta.producto_id
    ).join(Venta, DetalleVenta.venta_id == Venta.id
    ).filter(Venta.fecha.between(inicio_periodo, fin_periodo)
    ).group_by(Producto.id
    ).order_by(func.sum(UNIDADES_VENDIDAS).desc()
    ).limit(5).all()

    costo_periodo = db.session.query(
        func.coalesce(func.sum(COSTO_VENDIDO), 0)
    ).select_from(DetalleVenta).join(Venta, DetalleVenta.venta_id == Venta.id
    ).join(Producto, DetalleVenta.producto_id == Producto.id
    ).filter(Venta.fecha.between(inicio_periodo, fin_periodo)
    ).scalar()

    ganancia = float(total) - float(costo_periodo)

    for p in top_query:
        top_productos.append({
            'nombre': p.nombre,
            'cantidad': int(p.total_cantidad),
            'ingreso': float(p.total_ingreso)
        })

    # Ventas por método de pago
    ventas_por_metodo = db.session.query(
        func.coalesce(Venta.metodo_pago, 'Efectivo').label('metodo'),
        func.sum(Venta.total).label('total')
    ).filter(Venta.fecha.between(inicio_periodo, fin_periodo)
    ).group_by(func.coalesce(Venta.metodo_pago, 'Efectivo')).all()

    pagos = {
        'Efectivo': 0.0,
        'Yape': 0.0,
        'Tarjeta': 0.0
    }
    for m in ventas_por_metodo:
        if m.metodo in pagos:
            pagos[m.metodo] = float(m.total)

    return jsonify({
        'labels': labels,
        'valores': valores,
        'valores_ganancia': valores_ganancia,
        'total': float(total),
        'num_ventas': int(num_ventas),
        'ganancia': float(ganancia),
        'top_productos': top_productos,
        'pagos': pagos
    })


# ========================================================
#  API - Obtener productos (para autocompletar)
# ========================================================
@app.route('/api/productos')
@login_required
def api_productos():
    productos = Producto.query.filter_by(activo=True).order_by(Producto.nombre).all()
    ver_costo = current_user.is_admin
    return jsonify([{
        'id': p.id,
        'nombre': p.nombre,
        'codigo_barras': p.codigo_barras,
        'precio_venta': p.precio_venta,
        **({'precio_compra': p.precio_compra} if ver_costo else {}),
        'precio_blister': p.precio_blister or 0,
        'precio_caja': p.precio_caja or 0,
        'categoria': p.categoria or 'General',
        'stock': p.stock
    } for p in productos])

# ========================================================
#  API - Generar QR
# ========================================================
@app.route('/api/qr/<path:data>')
@login_required
def generar_qr(data):
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=4,
        border=0,
    )
    qr.add_data(data)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")
    
    img_io = BytesIO()
    img.save(img_io, 'PNG')
    img_io.seek(0)
    
    response = make_response(send_file(img_io, mimetype='image/png'))
    return response


if __name__ == '__main__':
    app.run(host='0.0.0.0', debug=True, port=5000)
