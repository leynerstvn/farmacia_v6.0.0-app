"""Stock por lotes. Producto.stock es siempre la suma de las cantidades de sus lotes."""
from datetime import date

from sqlalchemy import func

from database import db
from models import DetalleVentaLote, Lote


def lotes_con_stock(producto):
    """Lotes con unidades, primero el que vence antes; los que no tienen fecha van al final."""
    return Lote.query.filter(Lote.producto_id == producto.id, Lote.cantidad > 0).order_by(
        Lote.fecha_vencimiento.is_(None), Lote.fecha_vencimiento, Lote.id).all()


def vencidas_por_producto():
    """Unidades vencidas de cada producto: {producto_id: unidades}."""
    filas = db.session.query(Lote.producto_id, func.sum(Lote.cantidad)).filter(
        Lote.cantidad > 0, Lote.fecha_vencimiento < date.today()).group_by(Lote.producto_id)
    return {producto_id: int(unidades) for producto_id, unidades in filas}


def sincronizar(producto):
    """Actualiza en el producto el stock total y los datos del lote que vence antes."""
    lotes = lotes_con_stock(producto)
    producto.stock = sum(l.cantidad for l in lotes)
    if lotes:
        producto.lote = lotes[0].codigo or ''
        producto.fecha_vencimiento = lotes[0].fecha_vencimiento


def _lote_por_defecto(producto):
    """Lote al que entran unidades sin lote conocido: el más nuevo, de preferencia sin vencer."""
    lotes = Lote.query.filter_by(producto_id=producto.id).order_by(Lote.id.desc()).all()
    lote = next((l for l in lotes if not l.vencido), lotes[0] if lotes else None)
    if lote is None:
        lote = Lote(producto_id=producto.id, codigo=producto.lote or None,
                    fecha_vencimiento=producto.fecha_vencimiento, cantidad=0)
        db.session.add(lote)
    return lote


def nivelar(producto):
    """Cuadra los lotes con el stock si se cambió por fuera (p. ej. con una versión anterior)."""
    lotes = lotes_con_stock(producto)
    diferencia = producto.stock - sum(l.cantidad for l in lotes)
    if diferencia > 0:
        _lote_por_defecto(producto).cantidad += diferencia
    for lote in lotes:
        if diferencia >= 0:
            break
        quitar = min(lote.cantidad, -diferencia)
        lote.cantidad -= quitar
        diferencia += quitar


def ingresar(producto, unidades, codigo=None, fecha_vencimiento=None, detalle_compra_id=None):
    nivelar(producto)
    lote = Lote(producto_id=producto.id, codigo=codigo or None, fecha_vencimiento=fecha_vencimiento,
                cantidad=unidades, detalle_compra_id=detalle_compra_id)
    db.session.add(lote)
    sincronizar(producto)
    return lote


def descontar(producto, unidades, propias=None):
    """Saca unidades de los lotes y devuelve sus DetalleVentaLote.

    propias: {lote_id: unidades} que la venta ya tenía antes de editarla; se reutilizan primero,
    aunque el lote haya vencido después. El resto sale de lo que vence antes, sin usar lo vencido.
    """
    nivelar(producto)
    lotes = lotes_con_stock(producto)
    usadas, faltan = {}, unidades

    def tomar(lote, maximo):
        nonlocal faltan
        n = min(maximo, lote.cantidad, faltan)
        if n > 0:
            lote.cantidad -= n
            faltan -= n
            usadas[lote.id] = usadas.get(lote.id, 0) + n
        return n

    for lote in lotes:
        if propias and propias.get(lote.id):
            propias[lote.id] -= tomar(lote, propias[lote.id])
    for lote in lotes:
        if not lote.vencido:
            tomar(lote, faltan)
    if faltan:
        vencidas = sum(l.cantidad for l in lotes if l.vencido)
        aviso = f'Stock insuficiente para {producto.nombre}. Disponible: {unidades - faltan}'
        raise ValueError(aviso + (f' (hay {vencidas} unidades vencidas).' if vencidas else '.'))
    sincronizar(producto)
    return [DetalleVentaLote(lote_id=lote_id, unidades=n) for lote_id, n in usadas.items()]


def devolver(detalle):
    """Regresa a sus lotes las unidades de una línea de venta. Devuelve {lote_id: unidades}."""
    producto = detalle.producto
    nivelar(producto)
    devueltas = {}
    for asignado in detalle.lotes:
        asignado.lote.cantidad += asignado.unidades
        devueltas[asignado.lote_id] = devueltas.get(asignado.lote_id, 0) + asignado.unidades
    # Las ventas anteriores a los lotes no guardan de cuál salieron
    resto = detalle.unidades_descontadas - sum(devueltas.values())
    if resto > 0:
        lote = _lote_por_defecto(producto)
        lote.cantidad += resto
        db.session.flush()
        devueltas[lote.id] = devueltas.get(lote.id, 0) + resto
    sincronizar(producto)
    return devueltas
