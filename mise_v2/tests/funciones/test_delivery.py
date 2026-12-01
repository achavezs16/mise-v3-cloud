"""Pruebas de integración del flujo delivery de MISE v3."""

import base64
import json

from funciones.utiles import cargar
from pos_dominio import claves
from pos_dominio.infra.dynamodb import AlmacenDynamo


def evento_kinesis(pedidos):
    return {
        "Records": [
            {
                "kinesis": {
                    "sequenceNumber": str(i + 1),
                    "data": base64.b64encode(
                        json.dumps(pedido).encode("utf-8")
                    ).decode("ascii"),
                }
            }
            for i, pedido in enumerate(pedidos)
        ]
    }


def test_generacion_lote(nube):
    productor = cargar("pedidos-externos")

    pedidos = [
        productor._generar_pedido_mock("demo", "local_01")
        for _ in range(50)
    ]

    assert len({p["pedido_id"] for p in pedidos}) == 50

    for pedido in pedidos:
        assert pedido["total"] == sum(
            i["subtotal"] for i in pedido["items"]
        )
        assert pedido["subtotal"] == pedido["total"]

        for item in pedido["items"]:
            assert item["subtotal"] == (
                item["cantidad"] * item["precio_unitario"]
            )


def test_transferencia_y_persistencia(nube):
    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")

    pedidos = [
        productor._generar_pedido_mock("demo", "local_01")
        for _ in range(10)
    ]

    resultado = consumidor.lambda_handler(
        evento_kinesis(pedidos), None
    )

    assert resultado["batchItemFailures"] == []

    almacen = AlmacenDynamo(nube.dynamo)
    L = claves.local("demo", "local_01")

    for original in pedidos:
        guardado = almacen.pedido(L, original["pedido_id"])

        assert guardado is not None
        assert guardado.total == original["total"]
        assert guardado.estado == "abierto"
        assert guardado.n_items == len(original["items"])
        assert len(guardado.items) == len(original["items"])
        assert sum(i.subtotal for i in guardado.items) == guardado.total


def test_idempotencia_delivery(nube):
    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")

    pedido = productor._generar_pedido_mock("demo", "local_01")
    evento = evento_kinesis([pedido])

    primero = consumidor.lambda_handler(evento, None)
    assert primero["batchItemFailures"] == []

    antes = nube.dynamo.scan(
        TableName="operacion", Select="COUNT"
    )["Count"]

    segundo = consumidor.lambda_handler(evento, None)
    assert segundo["batchItemFailures"] == []

    despues = nube.dynamo.scan(
        TableName="operacion", Select="COUNT"
    )["Count"]

    assert antes == despues


def test_fallo_parcial_lote(nube):
    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")

    valido = productor._generar_pedido_mock("demo", "local_01")
    invalido = {"tenant_id": "demo"}

    resultado = consumidor.lambda_handler(
        evento_kinesis([valido, invalido]), None
    )

    assert resultado["batchItemFailures"] == [
        {"itemIdentifier": "2"}
    ]


class KinesisSimulado:

    def __init__(self):
        self.registros = []

    def describe_stream_summary(self, **kwargs):
        return {
            "StreamDescriptionSummary": {
                "StreamName": "pos-delivery-stream",
                "StreamStatus": "ACTIVE",
                "StreamARN": "arn:aws:kinesis:us-east-1:123456789012:stream/pos-delivery-stream",
                "OpenShardCount": 2,
                "RetentionPeriodHours": 24,
            }
        }

    def put_records(self, **kwargs):
        registros = kwargs["Records"]
        self.registros.extend(registros)
        return {
            "FailedRecordCount": 0,
            "Records": [
                {
                    "SequenceNumber": str(i + 1),
                    "ShardId": "shardId-000000000000",
                }
                for i in range(len(registros))
            ],
        }


def preparar_productor(monkeypatch):
    from pos_dominio.infra import aws

    monkeypatch.setenv("STREAM_DELIVERY_ACTIVO", "1")

    productor = cargar("pedidos-externos")
    kinesis = KinesisSimulado()
    cliente_original = aws.cliente

    monkeypatch.setattr(
        aws,
        "cliente",
        lambda servicio: (
            kinesis if servicio == "kinesis"
            else cliente_original(servicio)
        ),
    )

    return productor.lambda_handler, kinesis


def test_http_estado_delivery(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, _ = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "GET /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        sub="admin1",
    ))

    assert respuesta["statusCode"] == 200, respuesta


def test_http_importacion_delivery(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 50},
        sub="admin1",
    ))

    assert respuesta["statusCode"] in (200, 201, 202), respuesta
    assert len(kinesis.registros) == 50

    for registro in kinesis.registros:
        pedido = json.loads(registro["Data"])

        assert pedido["tenant_id"] == "demo"
        assert pedido["local_id"] == "local_01"
        assert registro["PartitionKey"] == "demo#local_01"


def test_http_delivery_rechaza_garzon(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    for metodo in ("GET", "POST"):
        respuesta = funcion(evento(
            f"{metodo} /locales/{{local_id}}/delivery/importar",
            {"local_id": "local_01"},
            {"cantidad": 10} if metodo == "POST" else None,
            sub="garzon1",
        ))

        assert respuesta["statusCode"] == 403, respuesta

    assert not kinesis.registros


def test_http_delivery_sin_autenticacion(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 10},
        sub=None,
    ))

    assert respuesta["statusCode"] == 401, respuesta
    assert not kinesis.registros


def test_http_delivery_otro_local(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "otro_local"},
        {"cantidad": 10},
        sub="admin1",
    ))

    assert respuesta["statusCode"] == 403, respuesta
    assert not kinesis.registros


def test_webhook_kinesis_activo(nube, monkeypatch):
    import hashlib
    import hmac
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    def put_record(**kwargs):
        kinesis.registros.append(kwargs)
        return {
            "SequenceNumber": "1",
            "ShardId": "shardId-000000000000",
        }

    monkeypatch.setattr(
        kinesis, "put_record", put_record, raising=False
    )

    datos = b'{"pedido": 1}'
    firma = hmac.new(
        b"secreto-de-prueba",
        datos,
        hashlib.sha256,
    ).hexdigest()

    respuesta = funcion(evento(
        "POST /webhooks/{plataforma}/{tenant_id}/{local_id}",
        {
            "plataforma": "demo",
            "tenant_id": "demo",
            "local_id": "local_01",
        },
        datos,
        sub=None,
        command_id=None,
        encabezados={"x-firma": firma},
    ))

    assert respuesta["statusCode"] == 202, respuesta
    assert len(kinesis.registros) == 1

    registro = kinesis.registros[0]
    pedido = json.loads(registro["Data"])

    assert registro["PartitionKey"] == "demo#local_01"
    assert pedido["tenant_id"] == "demo"
    assert pedido["local_id"] == "local_01"
    assert pedido["pedido_id"]


def test_http_importacion_fallos_parciales(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    def put_records(**kwargs):
        registros = kwargs["Records"]
        return {
            "FailedRecordCount": 1,
            "Records": [
                {"ErrorCode": "ProvisionedThroughputExceededException"}
            ] + [
                {"SequenceNumber": str(i)}
                for i in range(1, len(registros))
            ],
        }

    monkeypatch.setattr(kinesis, "put_records", put_records)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 50},
        sub="admin1",
    ))

    assert respuesta["statusCode"] == 200, respuesta

    datos = json.loads(respuesta["body"])

    assert datos["cantidad_solicitada"] == 50
    assert datos["enviados"] == 48
    assert len(datos["pedido_ids"]) == 48
    assert len(set(datos["pedido_ids"])) == 48
    assert datos["fallidos"] == 2


def test_http_importacion_500_pedidos(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 500},
        sub="admin1",
    ))

    assert respuesta["statusCode"] == 200, respuesta

    datos = json.loads(respuesta["body"])

    assert datos["enviados"] == 500
    assert len(datos["pedido_ids"]) == 500
    assert len(set(datos["pedido_ids"])) == 500
    assert datos["fallidos"] == 0
    assert len(kinesis.registros) == 500


def test_evento_delivery_compatible_con_procesador(nube):
    import gzip
    from pos_dominio import efectos
    from boto3.dynamodb.types import TypeDeserializer

    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")
    procesador = cargar("procesador-eventos")

    pedido = productor._generar_pedido_mock("demo", "local_01")

    resultado = consumidor.lambda_handler(
        evento_kinesis([pedido]), None
    )

    assert resultado["batchItemFailures"] == []

    L = claves.local("demo", "local_01")

    registro = nube.dynamo.get_item(
        TableName="operacion",
        Key={
            "PK": {"S": claves.eventos(L)},
            "SK": {"S": claves.sk_evento(pedido["event_id"])},
        },
    )["Item"]

    deserializador = TypeDeserializer()

    evento = {
        k: deserializador.deserialize(v)
        for k, v in registro.items()
    }

    assert evento["event_id"] == pedido["event_id"]
    assert evento["tipo"] == "delivery.ingresado"
    assert evento["origen"] == "delivery"
    assert evento["expira_en"] > 0

    assert efectos.agregados(evento) == []
    assert efectos.avisos(evento) == []
    assert efectos.mensaje_dte(evento) is None

    resultado = procesador.lambda_handler({
        "Records": [{
            "eventName": "INSERT",
            "dynamodb": {
                "SequenceNumber": "1",
                "NewImage": registro,
            },
        }],
    }, None)

    assert resultado["batchItemFailures"] == []

    objeto = nube.s3.get_object(
        Bucket=nube.bucket,
        Key=efectos.clave_archivo(evento),
    )

    archivado = json.loads(
        gzip.decompress(objeto["Body"].read())
    )

    assert archivado["event_id"] == pedido["event_id"]
    assert archivado["tipo"] == "delivery.ingresado"


def test_seguimiento_persistencia_delivery(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)
    consumidor = cargar("consumidor-delivery")

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 10},
        sub="admin1",
    ))

    assert respuesta["statusCode"] == 200
    datos = json.loads(respuesta["body"])
    pedido_ids = datos["pedido_ids"]

    assert len(pedido_ids) == 10
    assert len(set(pedido_ids)) == 10

    def consultar():
        respuesta = funcion(evento(
            "POST /locales/{local_id}/delivery/consultar",
            {"local_id": "local_01"},
            {"pedido_ids": pedido_ids},
            sub="admin1",
        ))
        assert respuesta["statusCode"] == 200, respuesta
        return json.loads(respuesta["body"])

    inicial = consultar()
    assert inicial["persistidos"] == 0
    assert inicial["pendientes"] == 10

    pedidos = [
        json.loads(r["Data"])
        for r in kinesis.registros
    ]

    resultado = consumidor.lambda_handler(
        evento_kinesis(pedidos[:5]), None
    )
    assert resultado["batchItemFailures"] == []

    parcial = consultar()
    assert parcial["persistidos"] == 5
    assert parcial["pendientes"] == 5

    resultado = consumidor.lambda_handler(
        evento_kinesis(pedidos[5:]), None
    )
    assert resultado["batchItemFailures"] == []

    final = consultar()
    assert final["persistidos"] == 10
    assert final["pendientes"] == 0
    assert len(final["pedidos"]) == 10
    assert {p["pedido_id"] for p in final["pedidos"]} == set(pedido_ids)
    assert sum(p["total"] for p in final["pedidos"]) == sum(
        p["total"] for p in pedidos
    )


def test_seguimiento_delivery_seguridad(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, _ = preparar_productor(monkeypatch)

    for sub, local_id, esperado in [
        ("garzon1", "local_01", 403),
        ("admin1", "otro_local", 403),
        (None, "local_01", 401),
    ]:
        respuesta = funcion(evento(
            "POST /locales/{local_id}/delivery/consultar",
            {"local_id": local_id},
            {"pedido_ids": []},
            sub=sub,
        ))

        assert respuesta["statusCode"] == esperado, respuesta


def test_seguimiento_delivery_aislamiento(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, _ = preparar_productor(monkeypatch)
    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")

    pedido = productor._generar_pedido_mock(
        "otro_tenant", "local_01"
    )

    resultado = consumidor.lambda_handler(
        evento_kinesis([pedido]), None
    )
    assert resultado["batchItemFailures"] == []

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/consultar",
        {"local_id": "local_01"},
        {"pedido_ids": [pedido["pedido_id"]]},
        sub="admin1",
    ))

    assert respuesta["statusCode"] == 200, respuesta
    datos = json.loads(respuesta["body"])

    assert datos["persistidos"] == 0
    assert datos["pendientes"] == 1
    assert datos["pedidos"] == []


# --- impresión en cocina, registro de fallos, idempotencia de la importación y archivo para Athena ---

def pedido_con_items(productor, items):
    pedido = productor._generar_pedido_mock("demo", "local_01")
    pedido["items"] = [
        {"item_id": f"it{i}", "producto_id": producto_id, "nombre": nombre, "precio_unitario": precio,
         "cantidad": cantidad, "subtotal": precio * cantidad, "notas": notas}
        for i, (producto_id, nombre, precio, cantidad, notas) in enumerate(items)
    ]
    pedido["subtotal"] = pedido["total"] = sum(i["subtotal"] for i in pedido["items"])
    return pedido


def test_delivery_imprime_en_cocina(nube):
    from pos_dominio import impresion

    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")

    # pizza → cuarto cocina → impresora imp_cocina; bebida → cuarto barra, sin impresora.
    pedido = pedido_con_items(productor, [("pizza", "Pizza", 8000, 2, "sin aceitunas"),
                                          ("bebida", "Bebida", 1500, 1, "")])

    assert consumidor.lambda_handler(evento_kinesis([pedido]), None)["batchItemFailures"] == []

    almacen = AlmacenDynamo(nube.dynamo)
    L = claves.local("demo", "local_01")

    [trabajo] = almacen.consultar(claves.TABLA_OPERACION, claves.impresora(L, "imp_cocina"), prefijo="PEND#")
    assert trabajo["pedido_id"] == pedido["pedido_id"]
    assert trabajo["tipo"] == "comanda"
    assert trabajo["estado"] == "pendiente"
    assert trabajo["GSI1PK"] == claves.VIGILAR_IMPRESION
    assert [linea["nombre"] for linea in trabajo["lineas"]] == ["Pizza"]

    texto = impresion.contenido(trabajo)
    assert "2 x Pizza" in texto
    assert "sin aceitunas" in texto
    assert pedido["orden_externa_id"] in texto

    guardado = almacen.pedido(L, pedido["pedido_id"])
    assert guardado.n_tandas == 1
    assert {i.estado for i in guardado.items} == {"enviado"}

    evento = almacen.consultar(claves.TABLA_OPERACION, claves.eventos(L), prefijo="EVT#")[0]
    assert {(r["cuarto_id"], r["estado"]) for r in evento["datos"]["impresion"]} == {
        ("cocina", "encolada"), ("barra", "sin_impresora")}


def test_delivery_registra_el_fallo(nube):
    consumidor = cargar("consumidor-delivery")

    invalido = {"tenant_id": "demo", "local_id": "local_01", "plataforma": "rappi", "orden_externa_id": "RAPPI-1",
                "pedido_id": "p-sin-items", "items": [], "subtotal": 0, "total": 0}

    resultado = consumidor.lambda_handler(evento_kinesis([invalido]), None)
    assert resultado["batchItemFailures"] == [{"itemIdentifier": "1"}]

    L = claves.local("demo", "local_01")
    [fallo] = AlmacenDynamo(nube.dynamo).consultar(claves.TABLA_OPERACION, claves.fallos(L), prefijo="FALLO#")
    assert fallo["consumidor"] == "consumidor-delivery"
    assert fallo["canal"] == "delivery"
    assert fallo["origen"] == "codigo"
    assert "p-sin-items" in fallo["referencia"]


def test_importacion_usa_el_catalogo_del_local(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 20},
        sub="admin1",
    ))
    assert respuesta["statusCode"] == 200, respuesta

    productos = {i["producto_id"] for r in kinesis.registros for i in json.loads(r["Data"])["items"]}
    # Solo productos activos del catálogo sembrado ("agotado" está inactivo).
    assert productos
    assert productos <= {"pizza", "bebida"}


def test_importacion_idempotente_por_command_id(nube, monkeypatch):
    from funciones.utiles import evento
    from pos_dominio import ids

    funcion, kinesis = preparar_productor(monkeypatch)
    consumidor = cargar("consumidor-delivery")
    command_id = ids.nuevo_ulid()

    def importar():
        respuesta = funcion(evento(
            "POST /locales/{local_id}/delivery/importar",
            {"local_id": "local_01"},
            {"cantidad": 10},
            sub="admin1",
            command_id=command_id,
        ))
        assert respuesta["statusCode"] == 200, respuesta
        return json.loads(respuesta["body"])["pedido_ids"]

    primera = importar()
    segunda = importar()
    assert primera == segunda
    assert len(set(primera)) == 10

    pedidos = [json.loads(r["Data"]) for r in kinesis.registros]
    assert len(pedidos) == 20
    assert pedidos[:10] == [{**p, "recibido_en": pedidos[i]["recibido_en"]} for i, p in enumerate(pedidos[10:])]

    # El consumidor descarta la segunda copia de cada pedido por su CMD#.
    assert consumidor.lambda_handler(evento_kinesis(pedidos), None)["batchItemFailures"] == []
    L = claves.local("demo", "local_01")
    externos = AlmacenDynamo(nube.dynamo).consultar(claves.TABLA_OPERACION, f"{L}#EXTERNO#UBEREATS") + \
        AlmacenDynamo(nube.dynamo).consultar(claves.TABLA_OPERACION, f"{L}#EXTERNO#RAPPI") + \
        AlmacenDynamo(nube.dynamo).consultar(claves.TABLA_OPERACION, f"{L}#EXTERNO#PEDIDOSYA")
    assert sorted(e["pedido_id"] for e in externos) == sorted(primera)


def test_importacion_exige_command_id(nube, monkeypatch):
    from funciones.utiles import evento

    funcion, kinesis = preparar_productor(monkeypatch)

    respuesta = funcion(evento(
        "POST /locales/{local_id}/delivery/importar",
        {"local_id": "local_01"},
        {"cantidad": 10},
        sub="admin1",
        command_id=None,
    ))

    assert respuesta["statusCode"] == 422, respuesta
    assert json.loads(respuesta["body"])["codigo"] == "COMMAND_ID_INVALIDO"
    assert not kinesis.registros


def test_archivo_delivery_para_athena(nube):
    import gzip
    from pos_dominio import efectos
    from pos_dominio.infra.dynamodb import desde_item

    productor = cargar("pedidos-externos")
    consumidor = cargar("consumidor-delivery")
    procesador = cargar("procesador-eventos")

    pedido = pedido_con_items(productor, [("pizza", "Pizza", 8000, 1, "")])
    assert consumidor.lambda_handler(evento_kinesis([pedido]), None)["batchItemFailures"] == []

    L = claves.local("demo", "local_01")
    registro = nube.dynamo.get_item(
        TableName="operacion",
        Key={"PK": {"S": claves.eventos(L)}, "SK": {"S": claves.sk_evento(pedido["event_id"])}},
    )["Item"]
    resultado = procesador.lambda_handler({"Records": [{
        "eventName": "INSERT", "dynamodb": {"SequenceNumber": "1", "NewImage": registro}}]}, None)
    assert resultado["batchItemFailures"] == []

    evento = desde_item(registro)
    clave = efectos.clave_delivery(evento)
    assert clave.startswith(f"delivery/tenant=demo/fecha={efectos.fecha_del_evento(evento)}/")

    fila = json.loads(gzip.decompress(nube.s3.get_object(Bucket=nube.bucket, Key=clave)["Body"].read()))
    assert fila["event_id"] == pedido["event_id"]
    assert fila["pedido_id"] == pedido["pedido_id"]
    assert fila["total"] == pedido["total"]
    assert fila["items_count"] == 1
    assert fila["cliente_nombre"] == pedido["cliente"]["nombre"]
    assert fila["cliente_direccion"] == pedido["direccion_despacho"]

    # Los demás eventos no se archivan en delivery/.
    assert efectos.clave_delivery({**evento, "tipo": "venta.cerrada"}) is None
