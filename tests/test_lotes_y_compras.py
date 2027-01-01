"""Ejecutar con: python -m unittest discover tests"""
import os
import unittest
from datetime import date, datetime, timedelta

import test_caja_y_roles  # prepara la ruta y la base de prueba antes de importar app
import app as modulo
import respaldos
from database import db
from models import Compra, DetalleVenta, Lote, Producto, RegistroCambio, Venta

HOY = date.today()
del_dia = lambda n: (HOY + timedelta(days=n)).isoformat()


class LotesYComprasTest(unittest.TestCase):
    cliente, pedir = test_caja_y_roles.CajaYRolesTest.cliente, test_caja_y_roles.CajaYRolesTest.pedir

    def setUp(self):
        test_caja_y_roles.CajaYRolesTest.setUp(self)  # Jabon: costo 2, precio 3, stock 100 sin lote
        self.p.stock = 0
        db.session.commit()

    def comprar(self, *items, **kw):
        return self.pedir(self.admin, 'post', '/compras/nueva',
                          json={'items': [{'producto_id': self.p.id, 'precio_unitario': 2, **i} for i in items], **kw})

    def vender(self, n, url='/ventas/nueva', **kw):
        return self.pedir(self.admin, 'post', url, json={'items': [{'producto_id': self.p.id, 'cantidad': n}], **kw})

    def lotes(self):
        cantidades = {l.codigo: l.cantidad for l in Lote.query.filter_by(producto_id=self.p.id)}
        self.assertEqual(sum(cantidades.values()), self.p.stock)
        return cantidades

    def post(self, url, **datos):
        return self.pedir(self.admin, 'post', url, data=datos)

    def tres_lotes(self):
        self.comprar({'cantidad': 10, 'lote': 'TARDE', 'fecha_vencimiento': del_dia(300)},
                     {'cantidad': 10, 'lote': 'PRONTO', 'fecha_vencimiento': del_dia(0)},
                     {'cantidad': 10, 'lote': 'VENCIDO', 'fecha_vencimiento': del_dia(-1)})

    def test_vende_primero_lo_que_vence_antes_y_nunca_lo_vencido(self):
        self.tres_lotes()
        vid = self.vender(12).json['venta_id']
        self.assertEqual(self.lotes(), {'TARDE': 8, 'PRONTO': 0, 'VENCIDO': 10})
        r = self.vender(9)
        self.assertEqual(r.status_code, 400)
        self.assertIn('10 unidades vencidas', r.json['error'])
        self.assertEqual(self.lotes(), {'TARDE': 8, 'PRONTO': 0, 'VENCIDO': 10})

        # Editar conserva los lotes de la venta aunque hayan vencido después
        Lote.query.filter_by(codigo='PRONTO').one().fecha_vencimiento = HOY - timedelta(days=5)
        db.session.commit()
        self.assertEqual(self.vender(11, f'/ventas/{vid}/editar').status_code, 200)
        self.assertEqual(self.lotes(), {'TARDE': 9, 'PRONTO': 0, 'VENCIDO': 10})
        self.assertEqual(self.pedir(self.admin, 'get', f'/ventas/{vid}/editar').status_code, 200)
        self.post(f'/ventas/{vid}/eliminar')
        self.assertEqual(self.lotes(), {'TARDE': 10, 'PRONTO': 10, 'VENCIDO': 10})

    def test_stock_cambiado_por_la_version_anterior_se_nivela(self):
        self.tres_lotes()
        self.p.stock = 25
        db.session.add(Venta(id=900, total=15, descuento=0, detalles=[DetalleVenta(
            producto_id=self.p.id, cantidad=5, unidades_descontadas=5, precio_unitario=3, subtotal=15)]))
        db.session.commit()
        self.post('/ventas/900/eliminar')
        self.assertEqual(self.p.stock, 30)
        self.lotes()

    def test_pantalla_de_lotes_y_formulario(self):
        self.tres_lotes()
        url = f'/productos/{self.p.id}/lotes'
        vencido = Lote.query.filter_by(codigo='VENCIDO').one()
        self.assertIn('Vencido', self.pedir(self.admin, 'get', url).text)
        self.post(url, lote_id=vencido.id, codigo='VENCIDO', fecha_vencimiento=del_dia(-1), cantidad=0, cantidad_vista=10)
        self.post(url, codigo='NUEVO', fecha_vencimiento='', cantidad=7)
        self.post(url, codigo='MALO', fecha_vencimiento='ayer', cantidad=7)
        self.assertEqual(self.lotes(), {'TARDE': 10, 'PRONTO': 10, 'VENCIDO': 0, 'NUEVO': 7})
        self.assertEqual(self.p.lote, 'PRONTO')

        datos = dict(nombre='Jabon', categoria='Higiene', precio_compra='2', precio_venta='3')
        editar = f'/productos/{self.p.id}/editar'
        self.post(editar, stock='1', **datos)  # con varios lotes no se toca el stock
        self.assertEqual(self.p.stock, 27)
        self.post('/productos/nuevo', stock='5', lote='X1', **{**datos, 'nombre': 'Gel'})
        gel = Producto.query.filter_by(nombre='Gel').one()
        # Se vendieron 2 mientras el formulario mostraba 7
        self.post(f'/productos/{gel.id}/editar', stock='10', stock_visto='7', lote='X2', fecha_vencimiento=del_dia(9),
                  **{**datos, 'nombre': 'Gel'})
        lote = Lote.query.filter_by(producto_id=gel.id).one()
        self.assertEqual((gel.stock, lote.cantidad, lote.codigo), (8, 8, 'X2'))

    def test_ganancia_usa_el_costo_del_dia(self):
        ganancia = lambda: self.pedir(self.admin, 'get', '/api/reportes/anual').json['ganancia']
        self.comprar({'cantidad': 50})
        self.vender(10)
        self.assertEqual(ganancia(), 10)
        # Línea antigua sin costo guardado: también queda fija al cambiar el costo
        DetalleVenta.query.update({'costo_unitario': None})
        db.session.commit()
        self.comprar({'cantidad': 1, 'precio_unitario': 2.5})
        self.assertEqual(self.p.precio_compra, 2.5)
        self.assertEqual(ganancia(), 10)
        self.vender(10)
        self.assertEqual(ganancia(), 15)
        datos = dict(nombre='Jabon', categoria='Higiene', precio_venta='3')
        self.post(f'/productos/{self.p.id}/editar', precio_compra='1', corregir_ventas='1', **datos)
        self.assertEqual(ganancia(), 40)
        self.comprar({'cantidad': 1, 'precio_unitario': 0})
        self.comprar({'cantidad': 1, 'precio_unitario': 9}, actualizar_costos=False)
        self.assertEqual(self.p.precio_compra, 1)

    def test_corregir_y_anular_compra(self):
        cid = self.comprar({'cantidad': 10, 'lote': 'A', 'precio_unitario': 2.2}).json['compra_id']
        compra = db.session.get(Compra, cid)
        d = compra.detalles[0].id
        corregir = lambda **kw: self.post(f'/compras/{cid}/corregir', **{
            'proveedor': 'Lab', f'cantidad_{d}': 10, f'precio_{d}': '2.2', f'lote_{d}': 'A', f'vence_{d}': '', **kw})
        vid = self.vender(4).json['venta_id']
        corregir(**{f'cantidad_{d}': 3})
        self.assertEqual(self.lotes(), {'A': 6})
        corregir(**{f'cantidad_{d}': 20, f'precio_{d}': '2.4', f'lote_{d}': 'B', f'vence_{d}': del_dia(30)})
        self.assertEqual(self.lotes(), {'B': 16})
        self.assertEqual((compra.total, compra.proveedor, self.p.precio_compra), (48, 'Lab', 2.4))
        self.post(f'/compras/{cid}/anular')
        self.assertFalse(compra.anulada)
        self.post(f'/ventas/{vid}/eliminar')
        self.post(f'/compras/{cid}/anular')
        self.assertTrue(compra.anulada)
        self.assertEqual(self.p.stock, 0)
        self.post(f'/compras/{cid}/anular')
        self.assertEqual(self.p.stock, 0)
        self.assertEqual(self.pedir(self.admin, 'get', f'/compras/{cid}').status_code, 200)

    def test_corregir_precio_arregla_ventas_hechas_con_ese_costo(self):
        self.comprar({'cantidad': 10, 'precio_unitario': 2})
        vieja = self.vender(1).json['venta_id']
        Venta.query.get(vieja).fecha = datetime.now() - timedelta(days=3)
        db.session.commit()
        # 20 en lugar de 2.5: la venta de hoy guardó un costo equivocado, la anterior no
        cid = self.comprar({'cantidad': 10, 'precio_unitario': 20}).json['compra_id']
        nueva = self.vender(1).json['venta_id']
        d = db.session.get(Compra, cid).detalles[0].id
        self.post(f'/compras/{cid}/corregir', **{f'cantidad_{d}': 10, f'precio_{d}': '2.5'})
        costo = lambda v: db.session.get(Venta, v).detalles[0].costo_unitario
        db.session.expire_all()
        self.assertEqual((costo(vieja), costo(nueva), self.p.precio_compra), (2, 2.5, 2.5))
        # Al anularla vuelve el costo anterior
        self.post(f'/compras/{cid}/anular')
        db.session.expire_all()
        self.assertEqual((costo(nueva), self.p.precio_compra, self.p.stock), (2, 2, 8))

    def test_quitar_un_producto_de_la_compra(self):
        otro = Producto(nombre='Gel', categoria='Higiene', precio_compra=4, precio_venta=6, stock=0)
        db.session.add(otro)
        db.session.commit()
        cid = self.comprar({'cantidad': 10}, {'cantidad': 5, 'producto_id': otro.id, 'precio_unitario': 5}).json['compra_id']
        compra = db.session.get(Compra, cid)
        a, b = [d.id for d in compra.detalles]
        datos = {f'cantidad_{a}': 10, f'precio_{a}': 2, f'cantidad_{b}': 0, f'precio_{b}': 5}
        vid = self.pedir(self.admin, 'post', '/ventas/nueva', json={'items': [{'producto_id': otro.id, 'cantidad': 1}]}).json['venta_id']
        self.post(f'/compras/{cid}/corregir', **datos)
        self.assertEqual((len(compra.detalles), otro.stock), (2, 4))
        self.post(f'/ventas/{vid}/eliminar')
        self.post(f'/compras/{cid}/corregir', **datos)
        db.session.expire_all()
        self.assertEqual((len(compra.detalles), compra.total, otro.stock, otro.precio_compra), (1, 20, 0, 4))
        self.post(f'/compras/{cid}/corregir', **{f'cantidad_{a}': 0, f'precio_{a}': 2})
        db.session.expire_all()
        self.assertEqual((len(compra.detalles), self.p.stock), (1, 10))

    def test_documento_proveedor_y_busqueda(self):
        uno = self.comprar({'cantidad': 1}, proveedor='Droguería Ñandú', documento='f001-25').json['compra_id']
        repetida = self.comprar({'cantidad': 1}, proveedor=' droguería  ÑANDÚ', documento='F001-25')
        self.assertIn(f'compra #{uno}', repetida.json['error'])
        self.assertEqual(self.p.stock, 1)
        dos = self.comprar({'cantidad': 2}, proveedor=' droguería  ÑANDÚ', documento='F001-26', credito=True).json['compra_id']
        self.assertEqual(db.session.get(Compra, dos).proveedor, 'Droguería Ñandú')
        self.comprar({'cantidad': 1}, documento='F001-25')  # sin proveedor no se puede saber si es la misma
        self.post(f'/compras/{uno}/anular')
        self.assertEqual(self.comprar({'cantidad': 1}, proveedor='Droguería Ñandú', documento='F001-25').status_code, 200)
        contar = lambda q: self.pedir(self.admin, 'get', f'/compras?{q}').text.count('>Ver</a>')
        self.assertEqual([contar(q) for q in ('', 'buscar=f001-26', 'buscar=jabon', 'buscar=nada', 'estado=debe',
                                              f'desde={del_dia(1)}', f'hasta={del_dia(0)}', 'desde=x')],
                         [4, 1, 4, 0, 1, 0, 4, 4])

    def test_deuda_a_proveedores(self):
        cid = self.comprar({'cantidad': 10}, credito=True, vence_pago=del_dia(-2), proveedor=' Lab ').json['compra_id']
        compra = db.session.get(Compra, cid)
        self.post(f'/compras/{cid}/pagar', monto='21')
        self.post(f'/compras/{cid}/pagar', monto='5')
        self.assertEqual(compra.saldo, 15)
        self.assertIn('Debes S/.15.00', self.pedir(self.admin, 'get', '/compras').text)
        self.post(f'/compras/{cid}/anular')
        self.assertFalse(compra.anulada)
        self.post(f'/compras/pagos/{compra.pagos[0].id}/anular')
        self.assertEqual(compra.saldo, 20)
        self.comprar({'cantidad': 1}, proveedor='Otro')
        self.assertEqual(self.pedir(self.admin, 'get', '/compras').text.count('<td>Otro</td>'), 1)
        self.assertEqual(self.comprar({'cantidad': 1}, credito=True, vence_pago='x').status_code, 400)
        self.assertEqual(Compra.query.count(), 2)

    def test_desactivar_conserva_historial(self):
        self.comprar({'cantidad': 10})
        vid = self.vender(1).json['venta_id']
        self.post(f'/productos/{self.p.id}/eliminar')
        self.assertFalse(self.p.activo)
        self.assertEqual(DetalleVenta.query.count(), 1)
        for url in ('/productos', '/ventas/nueva', '/compras/nueva'):
            self.assertNotIn('Jabon', self.pedir(self.admin, 'get', url).text)
        self.assertEqual(self.vender(1).status_code, 400)
        self.assertEqual(self.vender(2, f'/ventas/{vid}/editar').status_code, 200)
        self.assertIn('Jabon', self.pedir(self.admin, 'get', '/productos?desactivados=1').text)
        self.post(f'/productos/{self.p.id}/activar')
        self.assertEqual(self.vender(1).status_code, 200)
        self.post('/productos/nuevo', nombre='Sin uso', categoria='Higiene', precio_compra='1', precio_venta='2', stock='3')
        self.post(f"/productos/{Producto.query.filter_by(nombre='Sin uso').one().id}/eliminar")
        self.assertIsNone(Producto.query.filter_by(nombre='Sin uso').first())
        self.assertEqual(Lote.query.count(), 1)

    def test_reposicion(self):
        self.p.stock_minimo = 5
        db.session.commit()
        self.comprar({'cantidad': 40, 'fecha_vencimiento': del_dia(90)}, proveedor='Lab')
        self.vender(30)
        r, = modulo.calcular_reposicion(30, 30)
        self.assertEqual((r['vendido'], r['disponible'], r['sugerido'], r['dias_restantes'], r['proveedor']),
                         (30, 10, 25, 10, 'Lab'))
        self.assertEqual(modulo.calcular_reposicion(30, 5), [])
        Venta.query.update({'fecha': datetime.now() - timedelta(days=40)})
        db.session.commit()
        self.assertEqual(modulo.calcular_reposicion(30, 30), [])
        for extra in ('', '&excel=1'):
            self.assertEqual(self.pedir(self.admin, 'get', f'/reposicion?dias=60{extra}').status_code, 200)

    def test_respaldo_diario_y_descarga(self):
        ruta = modulo.ruta_sqlite()
        carpeta = respaldos.carpeta(ruta)
        for n in respaldos.listar(ruta):
            os.remove(os.path.join(carpeta, n))
        for i in range(1, 17):
            open(os.path.join(carpeta, f'farmacia_2020-01-{i:02d}.db'), 'w').close()
        modulo.ultimo_respaldo = None
        self.pedir(self.normal, 'get', '/')
        copias = respaldos.listar(ruta)
        self.assertEqual((len(copias), copias[0]), (14, f'farmacia_{HOY}.db'))
        self.post('/respaldos')
        self.assertEqual(len(respaldos.listar(ruta)), 15)
        r = self.pedir(self.admin, 'get', f'/respaldos/{copias[0]}')
        self.assertTrue(r.data.startswith(b'SQLite format 3'))
        self.assertEqual(self.pedir(self.normal, 'get', f'/respaldos/{copias[0]}').status_code, 302)
        self.assertEqual(self.pedir(self.admin, 'get', '/respaldos/..%2fapp.db').status_code, 404)
        self.assertEqual(self.pedir(self.admin, 'get', '/respaldos').status_code, 200)

    def test_nuevas_pantallas_solo_administrador(self):
        for url in ('/compras', '/compras/1', '/reposicion', '/respaldos', f'/productos/{self.p.id}/lotes'):
            self.assertEqual(self.pedir(self.normal, 'get', url).status_code, 302)
        self.assertEqual(RegistroCambio.query.count(), 0)


if __name__ == '__main__':
    unittest.main()
