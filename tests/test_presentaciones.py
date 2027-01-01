"""Ejecutar con: python -m unittest discover tests"""
import contextlib
import glob
import io
import os
import sqlite3
import sys
import tempfile
import unittest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
_tmp = tempfile.TemporaryDirectory()
os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(_tmp.name, 'app.db')

from app import app  # noqa: E402
from database import db  # noqa: E402
from actualizar_bd import migrar  # noqa: E402
from models import Compra, DetalleCompra, DetalleVenta, DetalleVentaLote, Lote, PagoCompra, Producto, Usuario, Venta  # noqa: E402

ESQUEMA_ANTERIOR = """
CREATE TABLE productos (id INTEGER PRIMARY KEY, nombre VARCHAR(200) NOT NULL, precio_compra FLOAT NOT NULL,
    precio_venta FLOAT NOT NULL, stock INTEGER NOT NULL, lote VARCHAR(100), fecha_vencimiento DATE,
    categoria VARCHAR(100));
CREATE TABLE compras (id INTEGER PRIMARY KEY, total FLOAT NOT NULL);
INSERT INTO compras VALUES (1, 5);
CREATE TABLE detalle_ventas (id INTEGER PRIMARY KEY, venta_id INTEGER NOT NULL, producto_id INTEGER NOT NULL,
    cantidad INTEGER NOT NULL, unidades_descontadas INTEGER DEFAULT 0, precio_unitario FLOAT, subtotal FLOAT);
CREATE TABLE detalle_compras (id INTEGER PRIMARY KEY, compra_id INTEGER NOT NULL, producto_id INTEGER NOT NULL,
    cantidad INTEGER NOT NULL, precio_unitario FLOAT, subtotal FLOAT);
CREATE TABLE ventas (id INTEGER PRIMARY KEY, total FLOAT NOT NULL);
INSERT INTO ventas VALUES (1, 27.1);
CREATE TABLE usuarios (id INTEGER PRIMARY KEY, email VARCHAR(120) NOT NULL);
INSERT INTO usuarios VALUES (1, 'a@b.c');
INSERT INTO productos (id, nombre, precio_compra, precio_venta, stock, lote, fecha_vencimiento) VALUES (1, 'Paracetamol', 0.1, 0.3, 437, 'A1', '2027-08-01'), (2, 'Gasa', 1, 2, 0, NULL, NULL);
INSERT INTO detalle_ventas VALUES (1,1,1,3,3,0.3,0.9), (2,1,1,2,20,2.5,5), (3,1,1,1,100,20,20), (4,1,1,4,0,0.3,1.2);
INSERT INTO detalle_compras VALUES (1,1,1,50,0.1,5);
"""


class MigracionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ruta = os.path.join(self.dir.name, 'farmacia.db')
        self.url = 'sqlite:///' + self.ruta
        self.sql(ESQUEMA_ANTERIOR)

    def sql(self, script):
        with contextlib.closing(sqlite3.connect(self.ruta)) as c:
            c.executescript(script)

    def filas(self, consulta, ruta=None):
        with contextlib.closing(sqlite3.connect(ruta or self.ruta)) as c:
            return c.execute(consulta).fetchall()

    def migrar(self, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            migrar(self.url, **kw)

    def respaldos(self):
        return glob.glob(os.path.join(self.dir.name, '*_respaldo_*.db'))

    def test_migra_conserva_datos_y_es_repetible(self):
        self.migrar()
        self.sql("UPDATE productos SET unidades_por_blister = 8")
        self.migrar()
        self.assertEqual(self.filas('SELECT producto_id, codigo, fecha_vencimiento, cantidad FROM lotes'),
                         [(1, 'A1', '2027-08-01', 437)])
        self.assertEqual(self.filas('SELECT stock, unidades_por_blister, unidades_por_caja FROM productos WHERE id = 1'),
                         [(437, 8, 100)])
        self.assertEqual([f[0] for f in self.filas('SELECT presentacion FROM detalle_ventas ORDER BY id')],
                         ['Unidad', 'Blíster', 'Caja', 'Unidad'])
        self.assertEqual(self.filas('SELECT presentacion, unidades_ingresadas FROM detalle_compras'), [('Unidad', 50)])
        self.assertEqual(len(self.respaldos()), 1)
        self.assertEqual(self.filas('SELECT stock FROM productos WHERE id = 1', self.respaldos()[0]), [(437,)])

    def test_revisar_no_cambia_nada(self):
        antes = self.filas('SELECT sql FROM sqlite_master')
        self.migrar(solo_revisar=True)
        self.assertEqual(self.filas('SELECT sql FROM sqlite_master'), antes)
        self.assertEqual(self.respaldos(), [])

    def test_si_falla_deshace_todo(self):
        self.sql("CREATE TRIGGER falla BEFORE UPDATE ON detalle_compras BEGIN SELECT RAISE(ABORT, 'x'); END")
        antes = self.filas('SELECT sql FROM sqlite_master')
        with self.assertRaises(Exception):
            self.migrar()
        self.assertEqual(self.filas('SELECT sql FROM sqlite_master'), antes)


class PresentacionesTest(unittest.TestCase):
    def setUp(self):
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        for modelo in (DetalleVentaLote, Lote, PagoCompra, DetalleVenta, DetalleCompra, Venta, Compra, Producto):
            modelo.query.delete()
        self.p = Producto(nombre="Ibuprofeno d'or", categoria='Medicamentos', precio_compra=0.5, precio_venta=1,
                          precio_blister=7, precio_caja=50, stock=100,
                          unidades_por_blister=8, unidades_por_caja=64)
        db.session.add(self.p)
        db.session.commit()
        self.c = app.test_client()
        self.c.post('/login', data={'email': 'admin@farmacia.com', 'password': 'admin123'})

    def enviar(self, url, *items):
        r = self.c.post(url, json={'items': [dict(producto_id=self.p.id, **i) for i in items]})
        db.session.expire_all()
        return r

    def form(self, **kw):
        datos = dict(nombre='X', categoria='Medicamentos', precio_compra='1', precio_venta='2', stock='5')
        return {**datos, **kw}

    def test_venta_descuenta_segun_producto(self):
        r = self.enviar('/ventas/nueva', {'cantidad': 2, 'presentacion': 'Blíster'}, {'cantidad': 1, 'presentacion': 'Caja'})
        self.assertEqual(r.json['total'], 64)
        self.assertEqual(self.p.stock, 20)
        self.assertEqual(self.enviar('/ventas/nueva', {'cantidad': 3, 'presentacion': 'Blíster'}).status_code, 400)
        self.assertEqual(self.p.stock, 20)

    def test_compra_ingresa_segun_producto(self):
        r = self.enviar('/compras/nueva', {'cantidad': 2, 'presentacion': 'Caja', 'precio_unitario': 30},
                        {'cantidad': 1, 'presentacion': 'Blíster'}, {'cantidad': 5})
        self.assertEqual(r.json['total'], 60 + 4 + 2.5)
        self.assertEqual(self.p.stock, 100 + 128 + 8 + 5)
        self.assertEqual([(d.presentacion, d.unidades_ingresadas) for d in DetalleCompra.query.order_by(DetalleCompra.id)],
                         [('Caja', 128), ('Blíster', 8), ('Unidad', 5)])

    def test_rechaza_items_invalidos(self):
        for url in ('/ventas/nueva', '/compras/nueva'):
            for item in ({'cantidad': 0}, {'cantidad': -1}, {'cantidad': 1.5}, {'cantidad': 1, 'presentacion': 'Saco'}):
                self.assertEqual(self.enviar(url, item).status_code, 400)
        self.assertEqual(self.p.stock, 100)
        self.assertEqual(Venta.query.count() + Compra.query.count(), 0)

    def test_editar_venta_conserva_unidades_originales(self):
        vid = self.enviar('/ventas/nueva', {'cantidad': 2, 'presentacion': 'Blíster'}).json['venta_id']
        self.p.unidades_por_blister = 20
        db.session.commit()
        self.assertEqual(self.c.get(f'/ventas/{vid}/editar').status_code, 200)
        self.enviar(f'/ventas/{vid}/editar', {'cantidad': 3, 'presentacion': 'Blíster'})
        self.assertEqual(self.p.stock, 100 - 24)
        self.assertIn('Blíster x8', self.c.get(f'/ventas/{vid}/imprimir_boleta').text)
        self.c.post(f'/ventas/{vid}/eliminar')
        db.session.expire_all()
        self.assertEqual(self.p.stock, 100)

    def test_reportes_costean_por_unidad(self):
        self.enviar('/ventas/nueva', {'cantidad': 2, 'presentacion': 'Blíster'})
        for tipo in ('diario', 'semanal', 'mensual', 'anual'):
            d = self.c.get(f'/api/reportes/{tipo}').json
            self.assertEqual(d['ganancia'], 14 - 16 * 0.5)
            self.assertEqual(d['top_productos'][0]['cantidad'], 16)
        self.assertEqual(self.c.get('/').status_code, 200)
        self.assertEqual(self.c.get('/ventas/exportar').status_code, 200)

    def test_editar_conserva_categoria_y_stock(self):
        import re
        pagina = self.c.get('/productos/nuevo').text
        valor = next(v for v in re.findall(r'<option value="([^"]*)"', pagina) if v.startswith('Cuidado'))
        self.assertEqual(valor, 'Cuidado Personal')
        for categoria in (valor, 'Otra antigua'):
            self.p.categoria = categoria
            db.session.commit()
            self.assertRegex(self.c.get(f'/productos/{self.p.id}/editar').text, rf'value="{categoria}" selected')
        antes = self.p.stock
        self.c.post(f'/productos/{self.p.id}/editar', data=self.form(stock='', stock_visto=antes, stock_minimo=''))
        db.session.expire_all()
        self.assertEqual(self.p.stock, antes)
        self.assertEqual(self.c.post('/productos/nuevo', data=self.form(stock='', stock_minimo='')).status_code, 302)

    def test_importe_en_letras_y_total_redondeado(self):
        from helpers import numero_a_letras
        self.assertEqual(numero_a_letras(19.9975), 'VEINTE CON 00/100')
        r = self.c.post('/ventas/nueva', json={'descuento': 3, 'items': [
            {'producto_id': self.p.id, 'cantidad': 1, 'precio_unitario': 1.55}]})
        self.assertEqual(r.json['total'], 1.5)

    def test_login_no_lleva_a_otros_sitios(self):
        for destino, esperado in (('https://malo.com', '/'), ('//malo.com', '/'), ('/\\malo.com', '/'), ('/caja', '/caja')):
            c = app.test_client()
            from flask import g
            g.pop('_login_user', None)
            Usuario.query.filter_by(email='admin@farmacia.com').one().set_password('otra-clave-1')
            db.session.commit()
            r = c.post('/login', query_string={'next': destino}, data={'email': 'admin@farmacia.com', 'password': 'otra-clave-1'})
            self.assertEqual(r.headers['Location'], esperado)
            Usuario.query.filter_by(email='admin@farmacia.com').one().set_password('admin123')
            db.session.commit()
        g.pop('_login_user', None)

    def test_laboratorio(self):
        self.c.post('/productos/nuevo', data=self.form(laboratorio=' Medifarma '))
        nuevo = Producto.query.filter_by(nombre='X').one()
        self.assertEqual(nuevo.laboratorio, 'Medifarma')
        self.assertIn('Lab. Medifarma', self.c.get('/productos?buscar=medifa').text)
        self.assertIn('<option value="Medifarma">', self.c.get('/productos/nuevo').text)
        self.c.post(f'/productos/{nuevo.id}/editar', data=self.form(laboratorio='Portugal'))
        db.session.expire_all()
        self.assertEqual(nuevo.laboratorio, 'Portugal')

    def test_formulario_producto(self):
        self.c.post('/productos/nuevo', data=self.form(unidades_por_blister='12', unidades_por_caja='36'))
        nuevo = Producto.query.filter_by(nombre='X').one()
        self.assertEqual((nuevo.unidades_por_blister, nuevo.unidades_por_caja), (12, 36))
        url = f'/productos/{nuevo.id}/editar'
        self.c.post(url, data=self.form(unidades_por_blister='0', unidades_por_caja='5'))
        self.c.post(url, data=self.form(categoria='Higiene'))
        db.session.expire_all()
        self.assertEqual((nuevo.unidades_por_blister, nuevo.unidades_por_caja), (12, 36))

    def test_costo_por_presentacion_y_aviso(self):
        self.c.post('/productos/nuevo', data=self.form(precio_compra='30', stock='1'))
        x = Producto.query.filter_by(nombre='X').one()
        self.assertTrue(x.costo_por_revisar)
        html = self.c.get('/productos?revisar=1').text
        self.assertIn('<strong>X</strong>', html)
        self.assertNotIn('Ibuprofeno', html)
        for por, esperado in (('Caja', 30 / 64), ('Blíster', 30 / 8), ('Unidad', 30)):
            self.c.post(f'/productos/{x.id}/editar', data=self.form(
                precio_compra='30', precio_compra_por=por, unidades_por_blister='8', unidades_por_caja='64'))
            db.session.expire_all()
            self.assertAlmostEqual(x.precio_compra, esperado)
        self.c.get('/logout')
        self.c.post('/login', data={'email': 'usuario@farmacia.com', 'password': 'usuario123'})
        self.assertNotIn('aviso-costos', self.c.get('/productos').text)


if __name__ == '__main__':
    unittest.main()
