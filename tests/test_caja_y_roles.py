"""Ejecutar con: python -m unittest discover tests"""
import unittest

from test_presentaciones import app, db
from models import DetalleCompra, DetalleVenta, Producto, Turno, Usuario, Venta


class CajaYRolesTest(unittest.TestCase):
    def setUp(self):
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        for modelo in (DetalleVenta, DetalleCompra, Venta, Turno, Producto):
            modelo.query.delete()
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


if __name__ == '__main__':
    unittest.main()
