"""Función Lambda `consumidor-delivery`: procesa registros de Amazon Kinesis Data Streams.

Por cada pedido de delivery, en una sola transacción de `operacion`:
1. CMD#<command_id> (idempotencia) e índice L#EXTERNO#<plataforma> / ORDEN#<orden> (deduplicación).
2. PEDIDO e ITEM#… ya enviados a cocina (tanda 1).
3. Un trabajo de impresión PEND#<trabajo> por cada impresora de cocina, con el mismo criterio que
   `pedidos` al enviar una tanda: producto del catálogo → cuarto → impresora activa. Un producto que no
   está en el catálogo o un cuarto sin impresora no genera trabajo (`sin_impresora`).
4. Evento delivery.ingresado (outbox), con los datos que archiva procesador-eventos para Athena.

Disparador: Stream `pos-delivery-stream` con EventSourceMapping de AWS Lambda (destino ante fallo:
cola pos-delivery-fallidos del catálogo).
Variables de entorno requeridas:
    - TABLA_OPERACION
    - TABLA_CONFIGURACION
    - LOG_LEVEL (opcional)

Respuestas:
    Devuelve `batchItemFailures` para soportar ReportBatchItemFailures en AWS Lambda.
    Los registros exitosos se marcan como procesados; si un registro falla, solo ese
    registro (y los posteriores) se reintentan según la política de bisect. Cada fallo queda
    registrado en <local>#FALLOS (infra/fallos.py).
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from pos_dominio import claves, ids
from pos_dominio.infra import aws, fallos
from pos_dominio.operaciones.pedidos import MAX_LINEAS_TANDA

aws.exigir_entorno("TABLA_OPERACION", "TABLA_CONFIGURACION")
log = logging.getLogger("pos.consumidor_delivery")
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

TABLA_OPERACION = os.environ["TABLA_OPERACION"]
MAX_ITEMS_TRANSACCION = 100
serializer = TypeSerializer()


def serializar(item: dict[str, Any]) -> dict[str, Any]:
    return {k: serializer.serialize(v) for k, v in item.items()}


def _put(item: dict[str, Any], *, condicion: bool = True) -> dict[str, Any]:
    put: dict[str, Any] = {"TableName": TABLA_OPERACION, "Item": serializar(item)}
    if condicion:
        put["ConditionExpression"] = "attribute_not_exists(PK)"
    return {"Put": put}


def _destinos_de_cocina(local_clave: str) -> tuple[dict, dict, dict]:
    """Catálogo, cuartos e impresoras del local (lectura eventual, como la carta)."""
    almacen = aws.almacen()
    catalogo = {p["producto_id"]: p for p in almacen.listar(claves.TABLA_CONFIGURACION, local_clave, "PROD#")}
    return catalogo, almacen.cuartos(local_clave), almacen.impresoras(local_clave)


def _items_por_cuarto(pk_ped: str, items: list[dict], catalogo: dict, recibido_en: str,
                      ahora_iso: str) -> OrderedDict[str, list[dict[str, Any]]]:
    """Ítems del pedido ya enviados a cocina (tanda 1), agrupados por el cuarto que los prepara."""
    por_cuarto: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for it in items:
        producto = catalogo.get(it["producto_id"]) or {}
        cuarto_id = producto.get("cuarto_id") or it.get("cuarto_id") or "DELIVERY"
        item_id = it.get("item_id") or ids.nuevo_ulid()
        por_cuarto.setdefault(cuarto_id, []).append({
            "PK": pk_ped,
            "SK": f"ITEM#{item_id}",
            "tipo_item": "ITEM",
            "item_id": item_id,
            "categoria": producto.get("categoria") or it.get("categoria", "delivery"),
            "cuarto_id": cuarto_id,
            "creado_en": recibido_en,
            "cobrado": 0,
            "observacion": it.get("notas", ""),
            "producto_id": it["producto_id"],
            "nombre": it["nombre"],
            "precio_unitario": int(it["precio_unitario"]),
            "cantidad": int(it["cantidad"]),
            "subtotal": int(it["subtotal"]),
            "notas": it.get("notas", ""),
            "estado": "enviado",
            "tanda": 1,
            "enviado_en": ahora_iso,
        })
    return por_cuarto


def _trabajos_de_impresion(local_clave: str, por_cuarto: dict, cuartos: dict, impresoras: dict, pedido_id: str,
                           plataforma: str, orden_externa_id: str, ahora_iso: str) -> tuple[list, list]:
    """Un trabajo PEND# por cuarto con impresora activa (mismo formato que `pedidos` al enviar una tanda)."""
    escrituras, impresion = [], []
    for cuarto_id, items_cuarto in por_cuarto.items():
        cuarto = cuartos.get(cuarto_id)
        impresora = impresoras.get(cuarto.impresora_id) if cuarto and cuarto.activo and cuarto.impresora_id else None
        nombre_cuarto = cuarto.nombre if cuarto else cuarto_id
        if impresora is None or not impresora.activa:
            impresion.append({"cuarto_id": cuarto_id, "cuarto": nombre_cuarto, "estado": "sin_impresora"})
            continue
        trabajo_id = ids.nuevo_ulid()
        escrituras.append(_put({
            "PK": claves.impresora(local_clave, impresora.impresora_id),
            "SK": claves.sk_trabajo_pendiente(trabajo_id),
            "tipo_item": "TRABAJO_IMPRESION", "trabajo_id": trabajo_id, "tipo": "comanda",
            "impresora_id": impresora.impresora_id, "pedido_id": pedido_id, "tanda": 1,
            "mesa_id": "DELIVERY", "mesa_numero": None, "sector": f"{plataforma} {orden_externa_id}",
            "cuarto": nombre_cuarto, "garzon": f"Delivery {plataforma}", "creado_en": ahora_iso, "origen": "delivery",
            "lineas": [{"cantidad": i["cantidad"], "nombre": i["nombre"], "modificador": None,
                        "observacion": i["observacion"]} for i in items_cuarto],
            "estado": "pendiente", "GSI1PK": claves.VIGILAR_IMPRESION, "GSI1SK": f"{ahora_iso}#{trabajo_id}",
        }))
        impresion.append({"cuarto_id": cuarto_id, "cuarto": nombre_cuarto, "estado": "encolada"})
    return escrituras, impresion


def _es_duplicado(error: ClientError) -> bool:
    """La transacción se canceló solo por las condiciones del CMD# o del pedido: el pedido ya estaba registrado."""
    codigo = error.response.get("Error", {}).get("Code")
    motivos = [m.get("Code", "None") for m in error.response.get("CancellationReasons", [])]
    return (codigo == "TransactionCanceledException" and len(motivos) >= 2
            and "ConditionalCheckFailed" in motivos[:2]
            and all(m in ("None", "ConditionalCheckFailed") for m in motivos))


def procesar_registro_kinesis(datos_pedido: dict[str, Any], dynamodb_client) -> list[dict[str, Any]]:
    """Aplica la transacción atómica en DynamoDB (tabla operacion) para un pedido de delivery.

    Devuelve el resultado de impresión por cuarto (`encolada` o `sin_impresora`)."""
    tenant_id = datos_pedido["tenant_id"]
    local_id = datos_pedido["local_id"]
    plataforma = datos_pedido["plataforma"].upper()
    orden_externa_id = datos_pedido["orden_externa_id"]
    pedido_id = datos_pedido["pedido_id"]
    command_id = datos_pedido.get("command_id", f"CMD-{pedido_id}")
    event_id = datos_pedido.get("event_id", f"EVT-{pedido_id}")
    L = claves.local(tenant_id, local_id)
    ahora_iso = datetime.now(timezone.utc).isoformat()
    recibido_en = datos_pedido.get("recibido_en", ahora_iso)

    pk_ped = f"{L}#PED#{pedido_id}"
    pk_cmd = f"{L}#CMD#{command_id}"
    pk_ext = f"{L}#EXTERNO#{plataforma}"
    pk_evt = f"{L}#EVT"

    items = datos_pedido.get("items", [])
    if not items or len(items) > MAX_LINEAS_TANDA:
        raise ValueError(f"El pedido debe contener entre 1 y {MAX_LINEAS_TANDA} items")

    cliente = datos_pedido.get("cliente") or {}
    repartidor = datos_pedido.get("repartidor") or {}
    catalogo, cuartos, impresoras = _destinos_de_cocina(L)

    transact_items = [
        # 1. Comando idempotente
        _put({
            "PK": pk_cmd,
            "SK": "CMD",
            "tipo_item": "CMD",
            "estado": "aplicado",
            "http_status": 200,
            "creado_en": ahora_iso,
            "expira_en": int(datetime.now(timezone.utc).timestamp()) + (48 * 3600),
        }),
        # 2. Índice de orden externa
        _put({
            "PK": pk_ext,
            "SK": f"ORDEN#{orden_externa_id}",
            "tipo_item": "EXTERNO_INDEX",
            "plataforma": plataforma.lower(),
            "orden_externa_id": orden_externa_id,
            "pedido_id": pedido_id,
            "total": int(datos_pedido["total"]),
            "recibido_en": recibido_en,
        }),
    ]

    # 3. Cabecera del pedido (PEDIDO): llega enviado a cocina en una sola tanda.
    transact_items.append(_put({
        "PK": pk_ped,
        "SK": "PEDIDO",
        "tipo_item": "PEDIDO",
        "tipo_pedido": "delivery",
        "pedido_id": pedido_id,
        "mesa_id": "DELIVERY",
        "garzon_id": "DELIVERY",
        "creado_en": recibido_en,
        "n_items": len(items),
        "n_tandas": 1,
        "pagado": 0,
        "propina_total": 0,
        "plataforma": plataforma.lower(),
        "orden_externa_id": orden_externa_id,
        "estado": "abierto",
        "version": 1,
        "subtotal": int(datos_pedido["subtotal"]),
        "propina": int(datos_pedido.get("propina", 0)),
        "total": int(datos_pedido["total"]),
        "cliente": cliente,
        "repartidor": repartidor,
        "recibido_en": recibido_en,
        "origen": "kinesis.stream",
    }))

    # 4. Ítems del pedido, agrupados por el cuarto que los prepara.
    por_cuarto = _items_por_cuarto(pk_ped, items, catalogo, recibido_en, ahora_iso)
    transact_items.extend(_put(item, condicion=False) for lista in por_cuarto.values() for item in lista)

    # 5. Trabajos de impresión: uno por cuarto con impresora activa.
    trabajos, impresion = _trabajos_de_impresion(L, por_cuarto, cuartos, impresoras, pedido_id, plataforma,
                                                 orden_externa_id, ahora_iso)
    transact_items.extend(trabajos)

    # 6. Evento Outbox para auditoría y analítica (procesador-eventos lo archiva en eventos/ y delivery/).
    transact_items.append(_put({
        "PK": pk_evt,
        "SK": f"EVT#{event_id}",
        "tipo_item": "EVT",
        "event_id": event_id,
        "v": 1,
        "registrado_en": ahora_iso,
        "usuario_id": "consumidor-delivery",
        "command_id": command_id,
        "origen": "delivery",
        "request_id": datos_pedido.get("request_id", ""),
        "expira_en": int(datetime.now(timezone.utc).timestamp()) + (7 * 24 * 3600),
        "tipo": "delivery.ingresado",
        "tenant_id": tenant_id,
        "local_id": local_id,
        "ocurrido_en": recibido_en,
        "datos": {
            "pedido_id": pedido_id,
            "plataforma": plataforma.lower(),
            "orden_externa_id": orden_externa_id,
            "total": int(datos_pedido["total"]),
            "subtotal": int(datos_pedido["subtotal"]),
            "propina": int(datos_pedido.get("propina", 0)),
            "metodo_pago": datos_pedido.get("metodo_pago", ""),
            "recibido_en": recibido_en,
            "cliente_nombre": cliente.get("nombre", ""),
            "cliente_telefono": cliente.get("telefono", ""),
            "cliente_direccion": cliente.get("direccion") or datos_pedido.get("direccion_despacho", ""),
            "repartidor_nombre": repartidor.get("nombre", ""),
            "items_count": len(items),
            "impresion": impresion,
        },
    }))

    if len(transact_items) > MAX_ITEMS_TRANSACCION:
        raise ValueError(f"El pedido excede {MAX_ITEMS_TRANSACCION} escrituras por transacción")

    try:
        dynamodb_client.transact_write_items(TransactItems=transact_items)
        log.info(f"Pedido delivery {pedido_id} ({plataforma}) guardado en DynamoDB.")
    except ClientError as e:
        if not _es_duplicado(e):
            raise
        log.warning(f"Pedido delivery duplicado: {pedido_id}")
    return impresion


def lambda_handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """Manejador principal de eventos Kinesis para AWS Lambda."""
    dynamodb = aws.cliente("dynamodb")
    fallidos = []

    registros = event.get("Records", [])
    log.info(f"Procesando lote de {len(registros)} registros de Kinesis...")

    for r in registros:
        kinesis_data = r.get("kinesis", {})
        seq_num = kinesis_data.get("sequenceNumber", "")
        raw_b64 = kinesis_data.get("data", "")
        datos_pedido: dict[str, Any] = {}

        try:
            cuerpo_bytes = base64.b64decode(raw_b64)
            datos_pedido = json.loads(cuerpo_bytes.decode("utf-8"))
            procesar_registro_kinesis(datos_pedido, dynamodb)
        except Exception as e:  # noqa: BLE001 - se reporta el registro y se reintenta desde él
            log.error(f"Error procesando registro Kinesis seq {seq_num}: {e}", exc_info=True)
            fallidos.append({"itemIdentifier": seq_num})
            datos = datos_pedido if isinstance(datos_pedido, dict) else {}
            fallos.registrar(consumidor="consumidor-delivery", canal="delivery", mensaje_id=str(seq_num), intento=1,
                             error=e, tenant_id=datos.get("tenant_id"), local_id=datos.get("local_id"),
                             referencia=f"pedido {datos.get('pedido_id')} ({datos.get('plataforma')})")

    return {"batchItemFailures": fallidos}
