"""Ejecutar con: python -m unittest discover tests"""
import unittest

from test_presentaciones import app, db
from models import (Compra, DetalleCompra, DetalleVenta, DetalleVentaLote, Lote, PagoCompra, Producto, RegistroCambio, SalidaCaja, Turno,
                    Usuario, Venta)


class CajaYRolesTest(unittest.TestCase):
    def setUp(self):
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        for modelo in (DetalleVentaLote, Lote, PagoCompra, DetalleVenta, DetalleCompra, Compra, Venta, SalidaCaja, Turno, RegistroCambio, Producto):
            modelo.query.delete()
        for u in Usuario.query:
            if u.email not in ('admin@farmacia.com', 'usuario@farmacia.com'):
                db.session.delete(u)
        self.p = Producto(nombre='Jabon', categoria='Higiene', precio_compra=2, precio_venta=3, stock=100)
        db.session.add(self.p)
        db.session.commit()
        self.admin = self.cliente('admin@farmacia.com', 'admin123')
        self.normal = self.cliente('usuario@farmacia.com', 'usuario123')

    def cliente(self, email, clave):
        c = app.test_client()
        # flask-login guarda el usuario en g, que aquí comparte el contexto de la prueba
        self.pedir(c, 'post', '/login', data={'email': email, 'password': clave})
        return c

    def pedir(self, c, metodo, url, **kw):
        from flask import g
        g.pop('_login_user', None)
        r = getattr(c, metodo)(url, **kw)
        g.pop('_login_user', None)
        db.session.expire_all()
        return r

    def vender(self, c, cantidad=1, **kw):
        return self.pedir(c, 'post', '/ventas/nueva',
                          json={'items': [{'producto_id': self.p.id, 'cantidad': cantidad}], **kw})

    def test_normal_no_ve_reportes_ni_costos(self):
        for url in ('/reportes', '/ventas/exportar'):
            self.assertEqual(self.pedir(self.normal, 'get', url).status_code, 302)
        self.assertEqual(self.pedir(self.normal, 'get', '/api/reportes/anual').status_code, 403)
        self.assertNotIn('precio_compra', self.pedir(self.normal, 'get', '/api/productos').json[0])
        inicio = self.pedir(self.normal, 'get', '/').text
        for texto in ('chartVentasSemana', 'Ingresos Hoy', 'Ganancia', 'Más Vendidos', 'nav-reportes'):
            self.assertNotIn(texto, inicio)
        self.assertIn('Próximos a Vencer', inicio)
        admin = self.pedir(self.admin, 'get', '/').text
        for texto in ('chartVentasSemana', 'Ganancia', 'nav-reportes'):
            self.assertIn(texto, admin)
        self.assertIn('precio_compra', self.pedir(self.admin, 'get', '/api/productos').json[0])
        self.assertEqual(self.pedir(self.admin, 'get', '/reportes').status_code, 200)

    def test_turno_completo(self):
        self.assertEqual(self.vender(self.normal).status_code, 400)
        self.assertEqual(self.pedir(self.normal, 'get', '/ventas/nueva').location, '/caja')
        self.pedir(self.normal, 'post', '/caja/abrir', data={'monto_inicial': '50'})
        self.pedir(self.normal, 'post', '/caja/abrir', data={'monto_inicial': '99'})
        t = Turno.query.one()
        self.assertEqual(t.monto_inicial, 50)
        vid = self.vender(self.normal, 4).json['venta_id']
        self.vender(self.normal, 2, metodo_pago='Yape')
        self.pedir(self.normal, 'post', f'/caja/{t.id}/cerrar', data={'monto_contado': '60'})
        self.assertIsNotNone(t.cerrado_en)

        admin = self.pedir(self.admin, 'get', '/caja').text
        for texto in ('S/.18.00', '<td>S/.6.00</td>', 'S/.62.00', 'Falta S/.2.00'):
            self.assertIn(texto, admin)
        propio = self.pedir(self.normal, 'get', '/caja').text
        self.assertIn('S/.18.00', propio)
        self.assertNotIn('Ganancia', propio)

        # Con la caja cerrada solo el administrador corrige la venta
        datos = {'items': [{'producto_id': self.p.id, 'cantidad': 1}]}
        self.assertEqual(self.pedir(self.normal, 'post', f'/ventas/{vid}/editar', json=datos).status_code, 403)
        self.assertEqual(self.p.stock, 94)
        self.assertEqual(self.pedir(self.admin, 'post', f'/ventas/{vid}/editar', json=datos).status_code, 200)
        self.assertEqual(db.session.get(Venta, vid).turno_id, t.id)

    def test_normal_solo_accede_a_sus_ventas_y_su_caja(self):
        vid = self.vender(self.admin).json['venta_id']
        self.assertIsNone(db.session.get(Venta, vid).turno_id)
        for ruta in ('', '/editar', '/imprimir_boleta', '/imprimir_factura'):
            self.assertEqual(self.pedir(self.normal, 'get', f'/ventas/{vid}{ruta}').status_code, 404)
        self.assertNotIn(f'#{vid}<', self.pedir(self.normal, 'get', '/ventas').text)
        self.assertIn(f'#{vid}<', self.pedir(self.admin, 'get', '/ventas').text)
        self.pedir(self.admin, 'post', '/caja/abrir')
        t = Turno.query.one()
        self.assertEqual(self.pedir(self.normal, 'post', f'/caja/{t.id}/cerrar').status_code, 404)
        self.pedir(self.normal, 'post', '/caja/abrir', data={'monto_inicial': 'nan'})
        self.assertEqual(Turno.query.count(), 1)
        self.pedir(self.normal, 'post', '/caja/abrir')
        otro = Turno.query.filter_by(usuario_id=Usuario.query.filter_by(rol='normal').one().id).one()
        self.pedir(self.admin, 'post', f'/caja/{otro.id}/cerrar')
        self.assertIsNotNone(otro.cerrado_en)

    def test_cuentas_y_claves(self):
        nuevo = {'email': ' Ana@Farmacia.com ', 'rol': 'normal', 'descuento_max': '5',
                 'clave': 'clave-de-ana', 'repetida': 'clave-de-ana'}
        self.pedir(self.normal, 'post', '/usuarios/nuevo', data=nuevo)
        for malo in ({'clave': 'corta', 'repetida': 'corta'}, {'repetida': 'otra-clave'}, {'rol': 'jefe'},
                     {'descuento_max': '101'}, {'descuento_max': 'nan'}, {'email': 'ADMIN@farmacia.com'}):
            self.pedir(self.admin, 'post', '/usuarios/nuevo', data={**nuevo, **malo})
        self.assertEqual(Usuario.query.count(), 2)
        self.pedir(self.admin, 'post', '/usuarios/nuevo', data=nuevo)
        u = Usuario.query.filter_by(email='ana@farmacia.com').one()
        self.assertFalse(u.is_admin)

        ana, otra = self.cliente('ana@farmacia.com', 'clave-de-ana'), self.cliente('ana@farmacia.com', 'clave-de-ana')
        self.assertEqual(self.pedir(ana, 'get', '/usuarios').status_code, 302)
        self.pedir(ana, 'post', '/mi-cuenta', data={'actual': 'mala', 'nueva': 'clave-nueva', 'repetida': 'clave-nueva'})
        self.assertTrue(u.check_password('clave-de-ana'))
        self.pedir(ana, 'post', '/mi-cuenta', data={'actual': 'clave-de-ana', 'nueva': 'clave-nueva', 'repetida': 'clave-nueva'})
        self.assertEqual(self.pedir(ana, 'get', '/caja').status_code, 200)
        self.assertEqual(self.pedir(otra, 'get', '/caja').status_code, 302)  # sesión anterior cerrada

        self.pedir(self.admin, 'post', f'/usuarios/{u.id}/estado')
        self.assertEqual(self.pedir(ana, 'get', '/caja').status_code, 302)
        self.assertEqual(self.pedir(self.cliente('ana@farmacia.com', 'clave-nueva'), 'get', '/caja').status_code, 302)
        yo = Usuario.query.filter_by(rol='admin').one()
        self.pedir(self.admin, 'post', f'/usuarios/{yo.id}/estado')
        self.assertTrue(yo.activo)
        self.assertEqual(self.pedir(self.admin, 'get', '/usuarios').status_code, 200)

    def test_clave_inicial_pide_cambio(self):
        r = self.pedir(app.test_client(), 'post', '/login', data={'email': 'admin@farmacia.com', 'password': 'admin123'})
        self.assertEqual(r.location, '/mi-cuenta')

    def test_limites_de_descuento_y_precio(self):
        self.pedir(self.normal, 'post', '/caja/abrir')
        item = {'producto_id': self.p.id, 'cantidad': 1}
        vender = lambda c, desc=0, **kw: self.pedir(
            c, 'post', '/ventas/nueva', json={'descuento': desc, 'items': [{**item, **kw}]}).status_code
        self.assertEqual(vender(self.normal, 10), 200)
        for desc in (11, -5, 'nan'):
            self.assertEqual(vender(self.normal, desc), 400)
        self.assertEqual(vender(self.admin, 50), 200)
        self.assertEqual(vender(self.admin, 101), 400)
        self.assertEqual(vender(self.normal, precio_unitario=1), 400)
        self.assertEqual(vender(self.normal, presentacion='Blíster'), 400)
        self.assertEqual(vender(self.admin, precio_unitario=1), 200)
        self.assertEqual(self.p.stock, 97)
        # Si luego sube el precio, la venta se puede corregir con el precio que tenía
        self.p.precio_venta = 5
        db.session.commit()
        vid = Venta.query.filter(Venta.turno_id.isnot(None)).one().id
        for precio, estado in ((3, 200), (4, 400), (5, 200)):
            r = self.pedir(self.normal, 'post', f'/ventas/{vid}/editar', json={'items': [{**item, 'precio_unitario': precio}]})
            self.assertEqual(r.status_code, estado)

    def test_compras_solo_administrador(self):
        self.assertEqual(self.pedir(self.normal, 'get', '/compras').status_code, 302)
        self.assertEqual(self.pedir(self.normal, 'get', '/compras/nueva').status_code, 302)
        datos = {'items': [{'producto_id': self.p.id, 'cantidad': 1}]}
        self.assertEqual(self.pedir(self.normal, 'post', '/compras/nueva', json=datos).status_code, 403)
        self.assertNotIn('nav-compras', self.pedir(self.normal, 'get', '/').text)
        self.assertEqual(self.pedir(self.admin, 'post', '/compras/nueva', json=datos).status_code, 200)

    def test_registro_de_cambios(self):
        vid = self.vender(self.admin, 2).json['venta_id']
        editar = lambda n: self.pedir(self.admin, 'post', f'/ventas/{vid}/editar',
                                      json={'items': [{'producto_id': self.p.id, 'cantidad': n}]})
        editar(2)
        self.assertEqual(RegistroCambio.query.count(), 0)  # guardar sin cambios no se registra
        editar(5)
        r = RegistroCambio.query.one()
        self.assertEqual((r.usuario, r.accion), ('admin@farmacia.com', 'Venta editada'))
        self.assertIn('Antes: S/.6.00', r.detalle)
        self.assertIn('Después: S/.15.00', r.detalle)
        self.pedir(self.admin, 'post', f'/ventas/{vid}/eliminar')
        self.assertEqual(self.p.stock, 100)
        pagina = self.pedir(self.admin, 'get', '/registro').text
        self.assertIn('Venta eliminada', pagina)
        self.assertIn('5 Unidad Jabon', pagina)
        self.assertEqual(self.pedir(self.normal, 'get', '/registro').status_code, 302)

    def test_salidas_de_caja(self):
        sacar = lambda c, **d: self.pedir(c, 'post', '/caja/salida', data=d)
        sacar(self.normal, monto='5', motivo='taxi')
        self.assertEqual(SalidaCaja.query.count(), 0)
        self.pedir(self.normal, 'post', '/caja/abrir', data={'monto_inicial': '50'})
        for d in ({'monto': '0', 'motivo': 'x'}, {'monto': '-5', 'motivo': 'x'}, {'monto': '5', 'motivo': ' '}):
            sacar(self.normal, **d)
        self.assertEqual(SalidaCaja.query.count(), 0)
        sacar(self.normal, monto='12.50', motivo='taxi')
        sacar(self.normal, monto='7', motivo='error')
        mala = SalidaCaja.query.filter_by(motivo='error').one().id
        self.assertEqual(self.pedir(self.admin, 'post', f'/caja/salida/{mala}/anular').status_code, 404)
        self.pedir(self.normal, 'post', f'/caja/salida/{mala}/anular')
        self.assertEqual(RegistroCambio.query.one().accion, 'Salida de caja anulada')
        t = Turno.query.one()
        self.pedir(self.normal, 'post', f'/caja/{t.id}/cerrar', data={'monto_contado': '37.5'})
        pagina = self.pedir(self.admin, 'get', '/caja').text
        self.assertIn('taxi: S/.12.50', pagina)
        self.assertIn('Cuadra', pagina)
        self.pedir(self.normal, 'post', f'/caja/salida/{SalidaCaja.query.one().id}/anular')
        self.assertEqual(SalidaCaja.query.count(), 1)


if __name__ == '__main__':
    unittest.main()
