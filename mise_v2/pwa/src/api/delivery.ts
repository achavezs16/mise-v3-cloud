import { leer, pedir } from "@/api/cliente"
import { crearComando, type Comando } from "@/api/comandos"
import { escribir } from "@/api/escribir"
import { L } from "@/api/rutas"

export interface EstadoDelivery {
  stream: string
  estado: string
  shards?: number
  retencion_horas?: number
  arn?: string
  activo: boolean
  mensaje?: string
}

export interface ResultadoImportacion {
  resultado: string
  stream: string
  cantidad_solicitada: number
  pedido_ids: string[]
  enviados: number
  fallidos: number
  duracion_ms: number
  plataformas: string[]
  mensaje: string
}

export const estadoDelivery = (localId: string): Promise<EstadoDelivery> =>
  leer<EstadoDelivery>(`${L(localId)}/delivery/importar`)

/** Una intención de importar: la pantalla conserva el comando para reintentar con el mismo X-Command-Id. */
export const comandoImportarDelivery = (localId: string, cantidad: number): Comando =>
  crearComando(localId, "POST", `${L(localId)}/delivery/importar`, { cantidad })

export const importarDelivery = (c: Comando): Promise<ResultadoImportacion> => escribir<ResultadoImportacion>(c)


export interface PedidoDeliveryPersistido {
  pedido_id: string
  plataforma: string
  total: number
  n_items: number
  recibido_en: string
  estado: string
}

export interface SeguimientoDelivery {
  consultados: number
  persistidos: number
  pendientes: number
  claves_sin_procesar: number
  pedidos: PedidoDeliveryPersistido[]
}

export const consultarDelivery = (
  localId: string,
  pedidoIds: string[]
): Promise<SeguimientoDelivery> =>
  pedir<SeguimientoDelivery>(
    "POST",
    `${L(localId)}/delivery/consultar`,
    { cuerpo: { pedido_ids: pedidoIds } }
  ).then((r) => r.datos)
