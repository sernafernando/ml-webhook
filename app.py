from flask import Flask, request, redirect, jsonify, send_from_directory
import os
import requests
import json
import base64
import hmac
import hashlib
from urllib.parse import urlsplit, urlunsplit
from dotenv import load_dotenv
from datetime import datetime
import time
import psycopg2
from psycopg2.extras import Json, execute_values
from zoneinfo import ZoneInfo
from psycopg2 import pool
from contextlib import contextmanager
import select
import socket
import threading
import re

from flask import has_request_context

from ml_line import ClientGone, MlLine

load_dotenv()

# ── Redis for SSE notifications (best-effort, never blocks webhook) ──
_redis_client = None
try:
    import redis as _redis_mod
    _redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    _redis_client = _redis_mod.Redis.from_url(_redis_url, decode_responses=True, socket_connect_timeout=2)
    _redis_client.ping()
    print(f"✅ Redis conectado para SSE ({_redis_url})")
except Exception as _redis_err:
    _redis_client = None
    print(f"⚠️ Redis no disponible — SSE deshabilitado: {_redis_err}")


def sse_notify(channel: str, data: dict = None):
    """
    Publish an SSE event to Redis pub/sub.
    Fire-and-forget: swallows all errors.
    Channel format: sse:{channel} (matches pricing-app SSEConnectionManager pattern).
    """
    if _redis_client is None:
        return
    try:
        import json as _json
        payload = _json.dumps({
            "channel": channel,
            "data": data or {},
            "timestamp": datetime.now(ZoneInfo("UTC")).isoformat(),
        })
        _redis_client.publish(f"sse:{channel}", payload)
    except Exception:
        pass  # Best-effort — never block the webhook

# The pool closes what comes back above its minimum: with 2, a burst opened a new connection for almost every notice.
# Only the server needs that; the workers and scripts that import this file keep 2.
db_pool = pool.ThreadedConnectionPool(
    10 if __name__ == "__main__" else 2, 20,
    dsn=os.getenv("DATABASE_URL")
)

# getconn() fails at once when the 20 are taken: a burst waits here instead of losing a notice.
_db_slots = threading.BoundedSemaphore(20)


@contextmanager
def db_cursor():
    if not _db_slots.acquire(timeout=10):
        raise RuntimeError("no free database connection in 10 s")
    try:
        conn = db_pool.getconn()
    except Exception:
        _db_slots.release()
        raise
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            db_pool.putconn(conn)
        finally:
            _db_slots.release()

app = Flask(__name__)

# Variables de entorno (todas con prefijo ML_)
ML_CLIENT_ID = os.getenv("ML_CLIENT_ID")
ML_CLIENT_SECRET = os.getenv("ML_CLIENT_SECRET")
ML_REDIRECT_URI = os.getenv("ML_REDIRECT_URI") or os.getenv("REDIRECT_URI")
ML_REFRESH_TOKEN = os.getenv("ML_REFRESH_TOKEN")

ACCESS_TOKEN = None
EXPIRATION = 0

DEBUG_WEBHOOK = os.getenv("DEBUG_WEBHOOK", "0") == "1"
FREE_SHIPPING_MIN_PRICE = float(os.getenv("FREE_SHIPPING_MIN_PRICE", "33000"))
WEBHOOKS_DEFAULT_LIMIT = int(os.getenv("WEBHOOKS_DEFAULT_LIMIT", "100"))
WEBHOOKS_MAX_LIMIT = int(os.getenv("WEBHOOKS_MAX_LIMIT", "500"))
WEBHOOK_PREVIEW_ASYNC = os.getenv("WEBHOOK_PREVIEW_ASYNC", "0") == "1"
WEBHOOKS_CURSOR_MODE = os.getenv("WEBHOOKS_CURSOR_MODE", "0") == "1"
WEBHOOK_TOPICS_CACHE_TTL = float(os.getenv("WEBHOOK_TOPICS_CACHE_TTL", "10"))
PREVIEW_QUEUE_KEY = os.getenv("PREVIEW_QUEUE_KEY", "queue:preview:resources")
PREVIEW_DEAD_QUEUE_KEY = os.getenv("PREVIEW_DEAD_QUEUE_KEY", "queue:preview:dead")
PROMOS_DIRTY_SET_KEY = os.getenv("PROMOS_DIRTY_SET_KEY", "promos:dirty:mlas")
PROMOS_WEBHOOK_ENABLED = os.getenv("PROMOS_WEBHOOK_ENABLED", "1") == "1"

_topics_cache = {"value": None, "expires_at": 0.0}
_topics_cache_lock = threading.Lock()

_sweep_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "processed": 0,
    "skipped": 0,
    "errors": 0,
    "total_enumerated": 0,
    "last_mla": None,
    "dry_run": False,
    "limit": None,
    "min_age_hours": 0,
    "stopped": None,  # why it ended before the last MLA
    "rate_limited": False,  # ML answered 429 and it left the rest for the next batch: not an error
}
_sweep_lock = threading.Lock()


FAVICON_DIR = "https://ml-webhook.gaussonline.com.ar/assets/white-g-BfxDaKwI.png"

# ---- Rate-limited ML API wrapper ----
# (connect, read). Sin timeout, requests espera para siempre: un socket que el
# otro lado nunca cierra se lleva puesto al worker, y el proxy deja de fallar
# para empezar a colgarse. Un consumidor puede reintentar un error; un cuelgue
# le come el worker a el tambien. El read es holgado a proposito: /orders/search
# sobre catalogos grandes es lento, pero lento no es infinito.
ML_HTTP_TIMEOUT = (5, 30)

_ml_line = MlLine(interval=0.15)  # one call every 150 ms at most (~6.6 per second), as always


def _client_still_there():
    """Whether whoever asked is still connected (Pricing gives up after 10 s)."""
    sock = request.environ.get("werkzeug.socket")
    if sock is None:
        return lambda: True

    def alive():
        try:
            poll = select.poll()  # select() refuses descriptors from 1024 on
            poll.register(sock, select.POLLIN)
            return not poll.poll(0) or bool(sock.recv(1, socket.MSG_PEEK))
        except (OSError, ValueError):  # ValueError: the socket is closed
            return False

    return alive


def _ml_wait_turn(url, droppable=True):
    """Waits for this call's turn to ML. Outside a request, or in the notices program's own, it is background work."""
    kind = "/".join(part for part in urlsplit(url).path.split("/") if part and not any(c.isdigit() for c in part[1:]))
    if not has_request_context() or request.path == "/api/ml/activity/resolve":
        _ml_line.wait_turn(kind, background=True)
    else:
        _ml_line.wait_turn(kind, alive=_client_still_there() if droppable and request.method == "GET" else None)

def ml_api_get(url, headers=None, params=None, max_retries=3):
    """GET a la API de ML con rate limiting y retry automático en 429."""
    for attempt in range(max_retries):
        _ml_wait_turn(url)
        res = requests.get(url, headers=headers, params=params, timeout=ML_HTTP_TIMEOUT)

        if res.status_code == 429:
            # retry-after header o backoff exponencial
            retry_after = int(res.headers.get("Retry-After", 0))
            backoff = max(retry_after, (2 ** attempt) * 1.5)
            print(f"⚠️ 429 Rate Limited (intento {attempt+1}/{max_retries}), esperando {backoff:.1f}s...")
            time.sleep(backoff)
            continue

        return res

    # si agotamos retries, devolver la última respuesta (429)
    print(f"❌ Rate limit agotado tras {max_retries} intentos para {url}")
    return res


# =============================================================
# Fase 0 de seguridad — helpers compartidos
# Ver docs/plan-autenticacion.md. Esto NO es autenticacion de
# consumidores (eso es Fase 2): son los arreglos que no requieren
# credenciales ni coordinar con nadie.
# =============================================================

ML_API_HOST = "api.mercadolibre.com"
ML_API_BASE = f"https://{ML_API_HOST}"

# Allowlist de prefijos de recurso que la app consume de verdad. Deducida
# leyendo las llamadas reales a la API de ML en este archivo:
#   /items/                   fetch_and_store_preview (rama ITEMS), render_ml_view,
#                             price_to_win, /prices y /prices/standard/quantity (PxQ)
#   /orders/                  fetch_and_store_preview (rama ORDERS)
#   /shipments/               fetch_and_store_preview (rama SHIPMENTS)
#   /post-purchase/v1/claims/ fetch_and_store_preview y render_ml_view (reclamos)
#   /seller-promotions/       _process_promotion_webhook y rutas de promociones
#   /users/                   datos del vendedor, items/search, shipping_options/free
#   /products/                busqueda y detalle de catalogo
#   /sites/                   busqueda por EAN dentro del sitio
#
# NO incluye /oauth/token a proposito: por ahi no se lee nada de negocio.
ML_RESOURCE_ALLOWLIST = (
    "/items/",
    "/orders/",
    "/shipments/",
    "/post-purchase/v1/claims/",
    "/seller-promotions/",
    "/users/",
    "/products/",
    "/sites/",
)


def build_ml_api_url(resource):
    """Construye la URL de la API de ML y valida el RESULTADO del parseo.

    Devuelve (url, None) si el destino resuelto es exactamente api.mercadolibre.com,
    o (None, motivo) si no lo es.

    Se valida la URL YA CONSTRUIDA y no el string de entrada a proposito. Un
    chequeo de prefijo sobre el input hay que acertarlo contra una lista de
    trucos que no se termina nunca: '@atacante.tld/x' hace que el hostname real
    sea atacante.tld, y '.atacante.tld/x' lo convierte en
    api.mercadolibre.com.atacante.tld. En los dos casos el header
    'Authorization: Bearer <token del vendedor>' sale hacia el atacante.
    Mirar lo que urlsplit resolvio de verdad es la unica forma que no depende de
    anticipar el ataque.

    Se devuelve la URL RECONSTRUIDA desde el parseo, no la concatenacion cruda,
    para que lo que se valido sea byte a byte lo que se manda. urlsplit descarta
    tab y newline embebidos; si mandaramos el string original, el cliente HTTP
    podria ver una URL distinta de la que validamos.
    """
    if not isinstance(resource, str) or not resource:
        return None, "resource vacio"

    # Los caracteres de control abren la puerta a que el parser y el cliente
    # HTTP lean cosas distintas. No hay recurso legitimo que los tenga.
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in resource):
        return None, "resource con caracteres de control"

    # Defensa SECUNDARIA: ningun recurso legitimo deja de empezar con '/'.
    if not resource.startswith("/"):
        return None, "resource debe empezar con '/'"

    url = f"{ML_API_BASE}{resource}"

    # Defensa PRIMARIA: verificar el host que realmente resolvio el parser.
    try:
        parsed = urlsplit(url)
    except ValueError as e:
        return None, f"resource no parseable: {e}"

    if parsed.scheme != "https":
        return None, f"scheme resuelto invalido: {parsed.scheme!r}"

    if parsed.hostname != ML_API_HOST:
        return None, f"host resuelto invalido: {parsed.hostname!r}"

    # hostname normaliza (baja a minuscula y saca userinfo/puerto). Comparar
    # tambien el netloc crudo descarta credenciales embebidas y puertos raros.
    if parsed.netloc != ML_API_HOST:
        return None, f"netloc resuelto invalido: {parsed.netloc!r}"

    return urlunsplit(parsed), None



# ---- Ingesta de ordenes: allowlist propia, mas angosta que la de render ----
#
# La ingesta de ventas de pricing-app consume exactamente tres recursos de
# lectura. /api/ml/render los sirve hoy, pero es un proxy de lectura arbitraria
# que esta en modo observacion y se va a cerrar (ver render_meli_resource), y
# /api/ml/preview solo acepta items. Construir una ingesta de produccion sobre
# cualquiera de las dos era atarla a una ruta que va a cambiar.
#
# Esta lista es de patrones completos, no de prefijos: ML_RESOURCE_ALLOWLIST
# habilita todo /orders/ y todo /shipments/ (incluye subrecursos con datos
# personales del comprador, como /orders/<id>/feedback). Aca solo entra lo que
# la ingesta necesita de verdad.
ML_ORDERS_PATTERNS = (
    re.compile(r"^/orders/search(\?[^\s]*)?$"),
    re.compile(r"^/orders/\d+$"),
    re.compile(r"^/shipments/\d+$"),
    # El desglose de costos del envio. Hace falta aparte de /shipments/<id>
    # porque la orden trae shipping_cost=null y el shipment solo trae base_cost,
    # que es el costo TOTAL: la parte que ML le cobra al vendedor esta en
    # senders[].cost. Deducirla como "la mitad de base_cost" seria asumir una
    # proporcion que ML puede cambiar sin avisar.
    re.compile(r"^/shipments/\d+/costs$"),
    # Que items viajan en un envio, con su order_id. Es la relacion
    # envio-orden autoritativa; inferirla desde las ordenes arriesga doble
    # conteo cuando un pack comparte envio.
    re.compile(r"^/shipments/\d+/items$"),
    # La identidad del pack. Reconstruirla cruzando pack_id entre las ordenes
    # barridas la deja incompleta si una hermana cae fuera de la ventana, y el
    # costo sale mas bajo que el real sin ningun sintoma. orders[] viene entero,
    # asi que distingue "pack de una sola orden" de "pack incompleto".
    re.compile(r"^/packs/\d+$"),
    # De que bolsillo sale cada descuento: trae supplier.funding_mode y
    # amounts.seller, que es lo que separa un cupon que pone ML de uno nuestro.
    re.compile(r"^/orders/\d+/discounts$"),
)



# ---- Facturacion: lectura para conciliar la liquidacion ----
#
# Por que hace falta aparte de /orders y /shipments: la orden no alcanza para el
# neto. Verificado contra la orden 2000018265495500: taxes.amount=null,
# payments[].taxes_amount=0.0, payments[].fee_details=null. Las retenciones y los
# impuestos solo aparecen del lado de facturacion.
#
# Por que NO se habilita /payments/<id> ni /collections/<id>, que serian el
# camino corto:
#   /payments/<id>     responde 404 "Payment not found": es la API de Mercado
#                      Pago, y el token de ML no la abre.
#   /collections/<id>  SI responde, pero devuelve datos personales del comprador
#                      (nombre del titular y numero de documento, aunque
#                      enmascarados). Mismo criterio que dejo afuera a
#                      /orders/<id>/feedback: la conciliacion no los necesita.
# El detalle de facturacion, en cambio, trae order_id, el concepto y el monto
# sin ningun dato del comprador.
#
# Ruta separada de /api/ml/orders a proposito: esta API tiene un rate limit
# propio de 5 requests por minuto POR CUENTA, mucho mas duro que el del resto.
ML_BILLING_PATTERNS = (
    re.compile(r"^/billing/integration/monthly/periods\?[^\s]*$"),
    re.compile(r"^/billing/integration/periods/key/[\w-]+/group/(?:ML|MP)/details(?:\?[^\s]*)?$"),
    # Los totales del periodo. No trae las retenciones impositivas (esas no
    # estan en la facturacion de ML), pero si total_amount, total_perception y
    # payment_collected, que son contra lo que se concilia la suma del detalle.
    re.compile(r"^/billing/integration/periods/key/[\w-]+/summary/details(?:\?[^\s]*)?$"),
    # Los documentos del periodo. Cada uno trae count_details, o sea cuantas
    # lineas de detalle tiene: es contra lo que un consumidor que pagina el
    # detalle verifica que no se le escapo una pagina.
    re.compile(r"^/billing/integration/periods/key/[\w-]+/documents(?:\?[^\s]*)?$"),
    # Cargos de ordenes puntuales, sin pasar por el periodo. El detalle de un
    # periodo topea en 10.000 con offset y hay periodos de 22.000+ cargos, asi
    # que mirar unas pocas ordenes por ahi obliga a paginar de mas. Este
    # endpoint las pide directo y ni siquiera necesita saber el periodo.
    re.compile(r"^/billing/integration/group/(?:ML|MP)/order/details(?:\?[^\s]*)?$"),
)

# El limite de ML es 5/min por cuenta. Se deja un intervalo mas holgado que
# 60/5=12s a proposito: el limite es de la CUENTA, no de este endpoint, y no
# somos el unico proceso que puede pegarle. Ademas la doc de ML dice que el dato
# es estatico durante el dia y que alcanza una consulta diaria, asi que nadie
# legitimo necesita ir mas rapido que esto.
BILLING_MIN_INTERVAL_SECONDS = 15



# ---- Inventario: stock y reposicion de Full para meli-full-report ----
#
# El reporte de Full necesita stock y ventas por item, pero no puede tener el
# token de ML: el refresh_token es de un solo uso y es de esta app. Si otro
# proceso lo refresca, a esta app se le invalida. /api/ml/render lo resolveria
# hoy, pero es el proxy arbitrario que se va a cerrar (ver ml_orders_read).
#
# Patrones completos y no prefijos, igual que ML_ORDERS_PATTERNS. Se compilan
# con re.ASCII porque sin el \d acepta digitos unicode ('MLA١٢٣'), que ML no
# emite y que no hay por que mandarle.
ML_INVENTORY_REPLENISHMENT_PATTERN = re.compile(
    # La reposicion de Full. Es el unico recurso de esta lista que ML atiende
    # recien con x-caller-id y x-caller-siteId (ver ml_inventory_read). country
    # queda fijo en AR: el vendedor es uno solo y es de MLA.
    r"/marketplace/fbm/user-products/MLAU\d+/replenishment\?country=AR",
    re.ASCII,
)
ML_INVENTORY_ITEMS_BULK_PATTERN = re.compile(
    r"/items/bulk\?ids=MLA\d+(?:,MLA\d+){0,19}(?:&attributes=body\.[\w.]+(?:,body\.[\w.]+)*)?",
    re.ASCII,
)
ML_INVENTORY_ITEMS_LEGACY_PATTERN = re.compile(
    r"/items\?ids=MLA\d+(?:,MLA\d+){0,19}(?:&attributes=[\w.]+(?:,[\w.]+)*)?", re.ASCII
)
ML_INVENTORY_PATTERNS = (
    # Multiget de items: available_quantity y sold_quantity de hasta 20 items
    # por request, que es el tope de ML. attributes solo recorta campos del
    # cuerpo, asi que habilitarlo no abre nada nuevo.
    # /items/bulk reemplaza a /items?ids= (ML depreca el segundo el 25/10/2026,
    # https://developers.mercadolibre.com.ar/es_ar/items-y-busquedas). En bulk
    # cada atributo lleva el prefijo `body.`.
    ML_INVENTORY_ITEMS_BULK_PATTERN,
    # Forma vieja: se sigue aceptando durante la transicion, pero NUNCA sale
    # asi hacia ML; ver ml_inventory_upstream_resource.
    ML_INVENTORY_ITEMS_LEGACY_PATTERN,
    # El stock por deposito del user product. Es lo que separa lo que esta en
    # Full de lo que esta en el deposito propio; el item solo trae el total.
    re.compile(r"/user-products/MLAU\d+/stock", re.ASCII),
    ML_INVENTORY_REPLENISHMENT_PATTERN,
)

_billing_lock = threading.Lock()
_billing_last_call = 0.0



# ---- Pagos de Mercado Pago: el neto liquidado y las retenciones ----
#
# Por que hay un segundo host aca. El neto NO existe del lado de ML: la orden
# trae el bruto y facturacion trae lo que ML cobra. Las retenciones se aplican
# cuando se libera la plata, o sea del lado de Mercado Pago, y con ellas el neto.
# Verificado contra el pago 176106034911: transaction_amount 730000, cargos
# 210830, net_received_amount 519170. Cierra exacto, y charges_details trae las
# retenciones discriminadas CON su jurisdiccion en el nombre
# (tax_withholding_sirtac-la_pampa), que es justo lo que no se puede calcular.
#
# Esto NO afloja la frontera de build_ml_api_url. Esa funcion sigue resolviendo
# unicamente api.mercadolibre.com. Aca hay un segundo host, igual de fijo y
# validado igual de duro: el peligro nunca fue "otro host", fue un host que
# elige quien llama. Ninguno de los dos lo elige el consumidor.
MP_API_HOST = "api.mercadopago.com"
MP_API_BASE = f"https://{MP_API_HOST}"

# Solo digitos. El id se interpola en la URL, asi que si aceptara texto libre
# seria la misma via de escape que build_ml_api_url existe para cerrar.
_MP_PAYMENT_ID = re.compile(r"^\d{1,24}$")


def build_mp_payment_url(payment_id):
    """Construye la URL del pago y valida el host que resolvio el parser.

    Misma defensa que build_ml_api_url y por la misma razon: se valida el
    resultado del parseo, no el string de entrada, y se devuelve la URL
    reconstruida para que lo que se manda sea byte a byte lo que se valido.
    """
    if not isinstance(payment_id, str) or not _MP_PAYMENT_ID.match(payment_id):
        return None, "payment_id debe ser un numero"

    parsed = urlsplit(f"{MP_API_BASE}/v1/payments/{payment_id}")
    if parsed.scheme != "https" or parsed.netloc != MP_API_HOST:
        return None, f"host resuelto invalido: {parsed.netloc!r}"

    return urlunsplit(parsed), None


def proyectar_pago(pago):
    """Deja solo los montos. El pago crudo trae la tarjeta del comprador (bin,
    primeros seis y ultimos cuatro digitos, titular), su IP, su mail y su
    documento. La conciliacion necesita seis numeros: el resto no se reparte.

    Es la excepcion a devolver el body de ML tal cual, y es deliberada. En
    /orders y /billing el payload es casi todo necesario; aca es casi todo
    innecesario y una parte es dato de tarjeta.
    """
    pago = pago if isinstance(pago, dict) else {}
    detalles = pago.get("transaction_details") or {}
    orden = pago.get("order") or {}

    cargos = []
    for c in (pago.get("charges_details") or []):
        montos = c.get("amounts") or {}
        cargos.append({
            "name": c.get("name"),
            "type": c.get("type"),
            "amount": montos.get("original"),
            "refunded": montos.get("refunded"),
        })

    return {
        "payment_id": pago.get("id"),
        "order_id": orden.get("id"),
        "status": pago.get("status"),
        "currency_id": pago.get("currency_id"),
        "date_approved": pago.get("date_approved"),
        "transaction_amount": pago.get("transaction_amount"),
        # El envio que pago el comprador. Sin esto la identidad del neto no
        # cierra sola: habria que ir a buscar paid_amount a la orden, y cuando
        # una orden tiene mas de un pago ese campo es el total de la ORDEN, no
        # el de ese pago. Con shipping_amount la cuenta queda entera adentro
        # del pago: transaction_amount + shipping_amount - cargos propios.
        "shipping_amount": pago.get("shipping_amount"),
        "coupon_amount": pago.get("coupon_amount"),
        # Cuanto se devolvio. Hace falta a nivel del pago porque el neto de un
        # pago devuelto sigue siendo POSITIVO: el pago 176756836953 tiene todo
        # reembolsado y net_received_amount 27614 igual. Sin este campo una
        # venta cancelada se muestra como si hubiera dejado plata.
        "transaction_amount_refunded": pago.get("transaction_amount_refunded"),
        # Ojo al usarlo: NO coincide con la suma de los charges_details de
        # type=tax. En el mismo pago devuelto, taxes_amount vale 0 mientras esos
        # cargos suman 1128. Se proyecta porque lo reporta MP, no porque sirva
        # para validar el desglose.
        "taxes_amount": pago.get("taxes_amount"),
        "total_paid_amount": detalles.get("total_paid_amount"),
        "net_received_amount": detalles.get("net_received_amount"),
        "charges_details": cargos,
    }


def ml_billing_resource_permitido(resource):
    return isinstance(resource, str) and any(p.match(resource) for p in ML_BILLING_PATTERNS)


def ml_inventory_upstream_resource(resource):
    """El resource que sale hacia ML. Se llama DESPUES de validar el allowlist.

    La forma vieja /items?ids= se reenvia como /items/bulk?ids= con cada
    attribute prefijado con `body.` (ML cierra el multiget viejo el
    25/10/2026). La respuesta bulk se devuelve tal cual: `code` pasa a
    `status_code` y cada elemento trae `id` en la raiz; el cliente de
    pricing-app acepta ambas claves, asi que no se normaliza aca.
    """
    if not ML_INVENTORY_ITEMS_LEGACY_PATTERN.fullmatch(resource):
        return resource
    base, _, attrs = resource.partition("&attributes=")
    bulk = base.replace("/items?ids=", "/items/bulk?ids=", 1)
    if not attrs:
        return bulk
    prefijados = ",".join(a if a.startswith("body.") else f"body.{a}" for a in attrs.split(","))
    return f"{bulk}&attributes={prefijados}"


def ml_inventory_resource_permitido(resource):
    # fullmatch y no match con '$': '$' tambien calza antes de un '\n' final.
    return isinstance(resource, str) and any(p.fullmatch(resource) for p in ML_INVENTORY_PATTERNS)



# ---- Reclamos y devoluciones: por que se cancelo una venta ----
#
# Sin esto, un comprador que se arrepintio antes de despachar y una devolucion
# con el producto ya en la calle se ven identicos, y para el neto no lo son.
#
# Se proyecta igual que el pago, y por la misma razon: el reclamo trae players[]
# con el user_id del comprador, y para saber el motivo y el estado no hace falta
# saber quien reclamo. Los subrecursos de conversacion (/messages, /attachments)
# quedan afuera: ahi si hay texto escrito por el comprador.
ML_CLAIMS_PATTERNS = (
    re.compile(r"^/post-purchase/v1/claims/search\?[^\s]*$"),
    re.compile(r"^/post-purchase/v1/claims/\d+$"),
)



# =============================================================
# Puente de actividad hacia los consumidores
# =============================================================
# La vista de ventas de pricing-app ordena por "ultima actividad", y ese dato no
# existe del lado de la orden: date_last_updated se mueve cuando cambia la orden,
# no cuando llega un mensaje del comprador o se abre un reclamo. Solo el webhook
# se entera de que algo paso.
#
# Lo que cruza el puente es el HECHO, no el contenido. Resolver el vinculo del
# lado del consumidor lo obligaria a pedirnos los recursos que lo resuelven, y
# esos traen la direccion del comprador (/shipments/<id>.receiver_address) y el
# texto de las conversaciones (/messages/<uuid>): seria repartir todo eso para
# que el otro extraiga un id y tire el resto. Se resuelve aca y afuera sale un
# id, un tipo y una fecha.
#
# Solo estos topics. De los 18 que llegan, items solo ya son 4,3 millones de
# eventos y ninguno es actividad de una venta.
ACTIVITY_TOPICS = ("orders_v2", "payments", "shipments", "post_purchase", "messages")

_ID_EN_PATH = re.compile(r"^/[a-z0-9\-/]*?(\d+)$", re.IGNORECASE)


def _id_final(resource):
    m = _ID_EN_PATH.match(resource or "")
    return int(m.group(1)) if m else None


def resolver_vinculo_actividad(topic, resource, get=None):
    """Devuelve (order_id, pack_id) para un evento, o (None, None).

    Best-effort a proposito: si ML no responde, el evento se registra igual sin
    vinculo. Un evento sin resolver se puede completar despues; uno perdido, no.
    """
    get = get or ml_api_get
    try:
        if topic == "orders_v2":
            # El unico que no cuesta una llamada: el id esta en el path.
            return _id_final(resource), None

        if topic == "shipments":
            envio_id = _id_final(resource)
            if envio_id is None:
                return None, None
            url, _ = build_ml_api_url(f"/shipments/{envio_id}")
            datos = get(url, headers=_auth_header()).json()
            return datos.get("order_id"), None

        if topic == "post_purchase":
            # El webhook manda tanto /claims/<id> como subrecursos suyos
            # (/actions-history), asi que el id se saca del segmento que sigue a
            # "claims" y no del final del path.
            m = re.search(r"/claims/(\d+)", resource or "")
            if not m:
                return None, None
            claim_id = m.group(1)
            url, _ = build_ml_api_url(f"/post-purchase/v1/claims/{claim_id}")
            datos = get(url, headers=_auth_header()).json()

            if datos.get("resource") == "order":
                return datos.get("resource_id"), None

            if datos.get("resource") == "shipment":
                # No es un callejon sin salida: el envio sabe de que orden es, y
                # un reclamo sobre un envio (cancel_purchase) es una venta
                # cancelada, justo lo que la vista necesita marcar.
                envio_id = datos.get("resource_id")
                if envio_id is None:
                    return None, None
                url, _ = build_ml_api_url(f"/shipments/{envio_id}")
                envio = get(url, headers=_auth_header()).json()
                return envio.get("order_id"), None

            return None, None

        if topic == "payments":
            # ML manda /collections/<id>, pero el pago vive en Mercado Pago.
            pago_id = _id_final(resource)
            if pago_id is None:
                return None, None
            url, motivo = build_mp_payment_url(str(pago_id))
            if url is None:
                return None, None
            datos = get(url, headers=_auth_header()).json()
            return (datos.get("order") or {}).get("id"), None

        if topic == "messages":
            # El resource es un UUID crudo, sin path. El tag es obligatorio: sin
            # el, ML responde 404. message_resources da el PACK, no la orden, y
            # con eso alcanza porque la vista agrupa por pack.
            if not resource:
                return None, None
            url, motivo = build_ml_api_url(f"/messages/{resource}?tag=post_sale")
            if url is None:
                return None, None
            datos = get(url, headers=_auth_header()).json()
            mensajes = datos.get("messages") or []
            for recurso in (mensajes[0].get("message_resources") or []) if mensajes else []:
                if recurso.get("name") == "packs":
                    return None, int(recurso["id"])
            return None, None

    except _MlNotNow:
        raise
    except Exception as e:
        print(f"\u26a0\ufe0f No se pudo resolver el vinculo de {topic} {resource!r}: {e}")

    # questions cae aca sin gastar una llamada: es preventa, tiene item_id y
    # ninguna orden, asi que preguntarle a ML seria buscar lo que no existe.
    return None, None


def _auth_header():
    return {"Authorization": f"Bearer {get_token()}"}



# Destino del ping. Inerte mientras no este configurado: nadie tiene que
# apagarlo para que el puente funcione, porque el pull no depende de el.
ACTIVITY_PING_URL = os.getenv("ACTIVITY_PING_URL")
# El receptor exige autenticacion. Sin token el ping sale igual pero sin header,
# y ahi esta la trampa: requests NO levanta excepcion ante un 401, asi que el
# ping rechazado no falla, simplemente no hace nada, en silencio. Por eso
# tambien se mira el status de la respuesta mas abajo.
ACTIVITY_PING_TOKEN = os.getenv("ACTIVITY_PING_TOKEN")

# Ultimo intento de ping, para diagnostico. El unico que sabe si el ping llego es
# el proceso que lo manda (worker_notices): del lado del receptor no se ve si salio, y desde afuera no se ve
# ni la configuracion ni la respuesta. Sin esto, saber si el circuito esta
# cerrado exige entrar al servidor a mirar logs.
_ultimo_ping = None
# Corto a proposito. El ping corre en el camino de una notificacion de ML y no
# vale un solo segundo de mas: si el destino no contesta rapido, que se pierda.
ACTIVITY_PING_TIMEOUT = (2, 3)



def _sin_token(texto):
    """Saca el token de un texto antes de exponerlo. Un mensaje de error puede
    traer la URL o el header adentro."""
    if ACTIVITY_PING_TOKEN and texto:
        return texto.replace(ACTIVITY_PING_TOKEN, "<token>")
    return texto


def notificar_actividad(topic):
    """Avisa que hay novedades. No manda el evento: dice "vení a buscar".

    Esa asimetria es todo el diseno. El dato viaja por el canal confiable (el
    pull con cursor) y la urgencia por el canal barato. Si el ping se pierde no
    se pierde nada, porque el proximo pull lo levanta igual; y en cuanto alguien
    dependa de que el ping llegue siempre, volvimos al push con sus problemas y
    sin sus garantias.

    Respeta el mismo filtro de topics que el endpoint: items y price_suggestion
    son el grueso del volumen y no son actividad de una venta, asi que
    despertarian el pull del consumidor para nada.
    """
    if not ACTIVITY_PING_URL or topic not in ACTIVITY_TOPICS:
        return

    # Sin token no se manda el header: un "Bearer " pelado es peor que nada,
    # porque parece configurado y falla igual.
    headers = {"Authorization": f"Bearer {ACTIVITY_PING_TOKEN}"} if ACTIVITY_PING_TOKEN else {}

    global _ultimo_ping

    try:
        res = requests.post(ACTIVITY_PING_URL, headers=headers, timeout=ACTIVITY_PING_TIMEOUT)
        _ultimo_ping = {
            "cuando": datetime.now(ZoneInfo("UTC")).isoformat(),
            "topic": topic,
            "status": res.status_code,
            "error": None,
        }
        if res.status_code >= 400:
            # El token nunca va al log.
            print(f"\u26a0\ufe0f Ping de actividad rechazado ({topic}): status={res.status_code}")
    except Exception as e:
        _ultimo_ping = {
            "cuando": datetime.now(ZoneInfo("UTC")).isoformat(),
            "topic": topic,
            "status": None,
            "error": _sin_token(str(e)),
        }
        # Best-effort de verdad: no se reintenta ni se propaga. El pull cubre
        # el hueco sin que nadie se entere.
        print(f"\u26a0\ufe0f Ping de actividad fallido ({topic}): {e}")


def ml_claims_resource_permitido(resource):
    return isinstance(resource, str) and any(p.match(resource) for p in ML_CLAIMS_PATTERNS)


def proyectar_reclamo(reclamo):
    """Deja el motivo, el estado, las fechas y a que orden o envio aplica."""
    reclamo = reclamo if isinstance(reclamo, dict) else {}
    return {
        "id": reclamo.get("id"),
        "type": reclamo.get("type"),
        "stage": reclamo.get("stage"),
        "status": reclamo.get("status"),
        "reason_id": reclamo.get("reason_id"),
        "resolution": reclamo.get("resolution"),
        "resource": reclamo.get("resource"),
        "resource_id": reclamo.get("resource_id"),
        "parent_id": reclamo.get("parent_id"),
        "quantity_type": reclamo.get("quantity_type"),
        "claimed_quantity": reclamo.get("claimed_quantity"),
        "fulfilled": reclamo.get("fulfilled"),
        "date_created": reclamo.get("date_created"),
        "last_updated": reclamo.get("last_updated"),
    }


_ES_PACK = re.compile(r"^/packs/\d+$")
_ES_COSTS = re.compile(r"^/shipments/\d+/costs$")


def sin_comprador(resource, cuerpo):
    """Saca del cuerpo los campos que identifican al comprador.

    Se filtra en vez de confiar en que el consumidor no los persista: que un dato
    no se guarde depende de que alguien se acuerde, cada vez y en cada consumidor
    nuevo; que no llegue, no depende de nadie. Mismo criterio que deja players[]
    fuera de los reclamos.

    No es una proyeccion: se saca el campo y todo lo demas sale tal cual. En el
    pack sigue viniendo status_detail, que dice QUIEN cancelo sin identificar a
    nadie; en los costos siguen viniendo receiver.cost y senders[].cost, que son
    el desglose que se consume.
    """
    if not isinstance(cuerpo, dict):
        return cuerpo

    resource = resource or ""

    if _ES_PACK.match(resource):
        return {k: v for k, v in cuerpo.items() if k != "buyer"}

    if _ES_COSTS.match(resource):
        receiver = cuerpo.get("receiver")
        if isinstance(receiver, dict) and "user_id" in receiver:
            cuerpo = dict(cuerpo)
            # Solo el user_id: el receiver es el comprador, pero su cost y sus
            # descuentos son parte del costo del envio. El user_id de senders
            # queda: ese somos nosotros.
            cuerpo["receiver"] = {k: v for k, v in receiver.items() if k != "user_id"}

    return cuerpo


def ml_orders_resource_permitido(resource):
    """True si el resource es uno de los tres que la ingesta puede leer."""
    return isinstance(resource, str) and any(p.match(resource) for p in ML_ORDERS_PATTERNS)


def ml_resource_in_allowlist(resource):
    """True si el resource matchea un prefijo conocido y legitimo."""
    return isinstance(resource, str) and resource.startswith(ML_RESOURCE_ALLOWLIST)


# ---- OAuth state firmado (stateless) ----

# Ventana de validez del state. Un login normal tarda segundos; 10 minutos
# cubren al usuario que se distrae sin dejar el state usable por horas.
OAUTH_STATE_MAX_AGE_SECONDS = 600


def _oauth_state_key():
    return (ML_CLIENT_SECRET or "").encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def generate_oauth_state(now=None):
    """Genera un state firmado con HMAC-SHA256 sobre ML_CLIENT_SECRET.

    Formato: <payload_b64url>.<firma_b64url>, con payload '<timestamp>:<nonce>'.

    Es stateless a proposito. Guardar el state en un dict en memoria o en la
    session de Flask rompe el login cuando la app corre con varios workers: lo
    genera un proceso y lo verifica otro, que no lo tiene. La falla aparece de
    forma intermitente y es dificilisima de diagnosticar.
    """
    issued_at = int(now if now is not None else time.time())
    nonce = _b64url_encode(os.urandom(9))
    payload_b64 = _b64url_encode(f"{issued_at}:{nonce}".encode("utf-8"))
    signature = hmac.new(
        _oauth_state_key(), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    return f"{payload_b64}.{_b64url_encode(signature)}"


def verify_oauth_state(state, now=None):
    """Verifica firma y frescura del state. Devuelve (True, None) o (False, motivo)."""
    # Falla cerrado: sin secreto la firma la puede forjar cualquiera que conozca
    # el esquema. Rechazar no cuesta nada porque el canje del code contra ML
    # tampoco funciona sin client_secret.
    if not ML_CLIENT_SECRET:
        return False, "ML_CLIENT_SECRET no configurado"

    if not state or not isinstance(state, str) or not state.isascii():
        return False, "state ausente o con caracteres invalidos"

    parts = state.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False, "state con formato invalido"

    payload_b64, signature_b64 = parts

    expected = hmac.new(
        _oauth_state_key(), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    try:
        received = _b64url_decode(signature_b64)
    except Exception:
        return False, "firma no decodificable"

    # compare_digest y nunca '==': la comparacion normal corta en el primer byte
    # distinto, y esa diferencia de tiempo deja adivinar la firma byte a byte.
    if not hmac.compare_digest(expected, received):
        return False, "firma invalida"

    try:
        issued_at = int(_b64url_decode(payload_b64).decode("utf-8").split(":", 1)[0])
    except Exception:
        return False, "payload invalido"

    age = (now if now is not None else time.time()) - issued_at
    if age > OAUTH_STATE_MAX_AGE_SECONDS:
        return False, "state vencido"
    # Tolerancia de clock skew entre workers; un state del futuro lejano no es normal.
    if age < -60:
        return False, "state con fecha futura"

    return True, None


def _clamp_limit(raw_limit):
    try:
        limit = int(raw_limit) if raw_limit is not None else WEBHOOKS_DEFAULT_LIMIT
    except (TypeError, ValueError):
        limit = WEBHOOKS_DEFAULT_LIMIT

    if limit < 1:
        limit = 1
    if limit > WEBHOOKS_MAX_LIMIT:
        limit = WEBHOOKS_MAX_LIMIT
    return limit


def _encode_webhooks_cursor(received_at: datetime, resource: str):
    raw = f"{received_at.isoformat()}|{resource}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8")


def _decode_webhooks_cursor(cursor: str):
    decoded = base64.urlsafe_b64decode(cursor.encode("utf-8")).decode("utf-8")
    ts_raw, resource = decoded.split("|", 1)
    return datetime.fromisoformat(ts_raw), resource


def _enqueue_preview_job(resource: str, attempt: int = 1):
    if _redis_client is None:
        return False, "redis_unavailable"
    try:
        payload = json.dumps({
            "resource": resource,
            "attempt": attempt,
            "enqueued_at": datetime.now(ZoneInfo("UTC")).isoformat(),
        })
        _redis_client.rpush(PREVIEW_QUEUE_KEY, payload)
        return True, None
    except Exception as err:
        return False, str(err)


def _run_preview_in_background(resource: str):
    def _target():
        try:
            fetch_and_store_preview(resource)
        except Exception:
            pass

    t = threading.Thread(target=_target, daemon=True)
    t.start()

_DEFAULT_BRACKET_FLOORS = (0, 33000, 50000)


def _parse_bracket_floors(raw):
    """Price floors of ML's seller shipping-cost brackets, ascending; the default on empty or invalid input."""
    try:
        floors = tuple(sorted({int(part) for part in (raw or "").split(",") if part.strip()}))
    except ValueError:
        return _DEFAULT_BRACKET_FLOORS
    if not floors or floors[0] != 0:
        return _DEFAULT_BRACKET_FLOORS
    return floors


# ML charges the seller a different shipping cost per item-price bracket (verified 2026-11-12:
# <33000 => 0, 33000..49999 and >=50000 differ). Quoting with item_id alone prices the item at its
# LIST price, so a promo below a floor was stored with the next bracket's cost.
SHIPPING_COST_BRACKET_FLOORS = _parse_bracket_floors(os.getenv("SHIPPING_COST_BRACKET_FLOORS", ""))

class _TtlMemo:
    """A bracket memo for `_quote_seller_shipping` that forgets entries after `ttl_seconds`, shared by the
    items-webhook path of one process (thread-safe), so ML rate changes reach it within the TTL."""

    def __init__(self, ttl_seconds):
        self._ttl = ttl_seconds
        self._entries = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            stored_at, value = entry
            if time.monotonic() - stored_at > self._ttl:
                del self._entries[key]
                return None
            return value

    def __setitem__(self, key, value):
        with self._lock:
            self._entries[key] = (time.monotonic(), value)


# Items webhooks reuse brackets like the sweep does: 2 ML calls (weight probe + sale_price) instead of 4
# for an MLA whose seller, billable weight, listing type, logistic type and mode were quoted recently.
_WEBHOOK_BRACKET_MEMO = _TtlMemo(ttl_seconds=int(os.getenv("SHIPPING_COST_MEMO_TTL_SECONDS", "21600")))

SHIPPING_COST_UPSERT_SQL = """
    INSERT INTO ml_seller_shipping_costs
        (mla_id, seller_id, list_cost, iva_included, currency_id,
         billable_weight, logistic_type, free_shipping, raw_payload,
         source, sale_price, cost_by_bracket, fetched_at)
    VALUES {values}
    ON CONFLICT (mla_id) DO UPDATE SET
        seller_id = EXCLUDED.seller_id,
        list_cost = EXCLUDED.list_cost,
        iva_included = EXCLUDED.iva_included,
        currency_id = EXCLUDED.currency_id,
        billable_weight = EXCLUDED.billable_weight,
        logistic_type = COALESCE(EXCLUDED.logistic_type, ml_seller_shipping_costs.logistic_type),
        free_shipping = EXCLUDED.free_shipping,
        raw_payload = EXCLUDED.raw_payload,
        source = EXCLUDED.source,
        sale_price = EXCLUDED.sale_price,
        cost_by_bracket = EXCLUDED.cost_by_bracket,
        fetched_at = NOW()
"""
SHIPPING_COST_ROW_TEMPLATE = "(%s, %s, %s, TRUE, %s, %s, %s, %s, %s, %s, %s, %s, NOW())"


class RateLimited(Exception):
    """ML answered 429 after the retries of `ml_api_get`."""


def _item_sale_price(mla_id, item_data, headers, stop_on_429=False):
    """The price the item sells at now (promo price when one is active); item.price when ML does not say."""
    res = ml_api_get(f"https://api.mercadolibre.com/items/{mla_id}/sale_price", headers=headers,
                     params={"context": "channel_marketplace"})
    if stop_on_429 and res.status_code == 429:
        raise RateLimited(mla_id)
    if res.status_code == 200:
        amount = (res.json() or {}).get("amount")
        if isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount > 0:
            return float(amount)
    price = (item_data or {}).get("price")
    print(f"⚠️ shipping_cost {mla_id}: sale_price no disponible (status={res.status_code}), uso item.price={price}")
    return float(price) if isinstance(price, (int, float)) and not isinstance(price, bool) else None


def _quote_seller_shipping(mla_id, item_data, headers, memo=None, stop_on_429=False):
    """The seller's shipping cost for this MLA in every price bracket, and at its current sale price.

    Each bracket is quoted with item_id + item_price=<floor> (floor 0 as price 1), so ML keeps the
    MLA's own billable weight, also under fulfillment. The highest floor is quoted first; it reveals
    the billable weight, and `memo` (a dict the caller keeps, e.g. one sweep) reuses the brackets of
    a previous MLA with the same seller, billable weight, listing type, logistic type and shipping mode
    (never for an MLA whose listing type is unknown).
    Returns None when any quote fails: a partial bracket list would misprice the missing ones.
    `stop_on_429` (the sweep): a 429 raises `RateLimited` instead.
    """
    item_data = item_data or {}
    seller_id = item_data.get("seller_id")
    if seller_id is None:
        print(f"⚠️ shipping_cost {mla_id}: seller_id ausente en item_data, skip")
        return None
    url = f"https://api.mercadolibre.com/users/{seller_id}/shipping_options/free"

    def quote(floor):
        params = {"item_id": mla_id, "verbose": "true", "item_price": floor or 1}
        res = ml_api_get(url, headers=headers, params=params)
        if res.status_code != 200:
            if res.status_code == 429:
                if stop_on_429:
                    raise RateLimited(mla_id)
                print(f"⚠️ shipping_cost {mla_id}: rate limited by ML (429) item_price={params['item_price']}, skip")
            else:
                print(f"⚠️ shipping_cost {mla_id}: status={res.status_code} item_price={params['item_price']}, skip")
            return None
        body = res.json() or {}
        cov = (body.get("coverage") or {}).get("all_country") or {}
        cost = cov.get("list_cost")
        if not isinstance(cost, (int, float)) or isinstance(cost, bool):
            print(f"⚠️ shipping_cost {mla_id}: sin list_cost item_price={params['item_price']}, skip")
            return None
        return body, cov

    floors = SHIPPING_COST_BRACKET_FLOORS
    top = quote(floors[-1])
    if top is None:
        return None
    top_body, top_cov = top
    shipping = item_data.get("shipping") or {}
    key = (seller_id, top_cov.get("billable_weight"), item_data.get("listing_type_id"),
           shipping.get("logistic_type"), shipping.get("mode"), floors)
    # without its listing type an MLA could take another listing's discount: quote it in full, never share it
    shareable = memo is not None and item_data.get("listing_type_id") is not None
    cached = memo.get(key) if shareable else None
    if cached is None:
        bodies = {floors[-1]: top_body}
        for floor in floors[:-1]:
            quoted = quote(floor)
            if quoted is None:
                return None
            bodies[floor] = quoted[0]
        cached = bodies
        if shareable:
            memo[key] = cached

    brackets = [
        {"min_price": floor, "list_cost": ((cached[floor].get("coverage") or {}).get("all_country") or {}).get("list_cost")}
        for floor in floors
    ]
    sale_price = _item_sale_price(mla_id, item_data, headers, stop_on_429)
    current_floor = max((f for f in floors if sale_price is not None and f <= sale_price), default=floors[-1])
    current_body = cached[current_floor]
    return {
        "seller_id": seller_id,
        "list_cost": next(b["list_cost"] for b in brackets if b["min_price"] == current_floor),
        "currency_id": top_cov.get("currency_id"),
        "billable_weight": top_cov.get("billable_weight"),
        "sale_price": sale_price,
        "cost_by_bracket": brackets,
        "raw_payload": current_body,
    }


def _shipping_cost_row(mla_id, quote, logistic_type, free_shipping, source):
    """The UPSERT parameters (SHIPPING_COST_ROW_TEMPLATE order) for one quoted MLA."""
    return (
        mla_id, quote["seller_id"], quote["list_cost"], quote["currency_id"],
        quote["billable_weight"], logistic_type, free_shipping, Json(quote["raw_payload"]),
        source, quote["sale_price"], Json(quote["cost_by_bracket"]),
    )


def _items_for_shipping(mla_ids, headers):
    """{mla: item} with the fields a shipping quote needs, read with the /items multiget (20 ids per call)."""
    items = {}
    for i in range(0, len(mla_ids), 20):
        chunk = mla_ids[i:i + 20]
        res = ml_api_get("https://api.mercadolibre.com/items", headers=headers, params={
            "ids": ",".join(chunk), "attributes": "id,seller_id,price,listing_type_id,shipping"})
        if res.status_code != 200:
            print(f"⚠️ sweep: /items multiget status={res.status_code} for {len(chunk)} MLAs")
            continue
        for entry in res.json() or []:
            body = (entry or {}).get("body") or {}
            if (entry or {}).get("code") == 200 and body.get("id"):
                items[body["id"]] = body
    return items


def _upsert_seller_shipping_cost(mla_id, item_data, source):
    """Best-effort: quote the seller shipping cost (per bracket and at the sale price) and UPSERT the row.

    Never raises — logs and swallows. Called from webhook flow (source="webhook")
    and from sweep job (source="sweep"). iva_included hardcoded TRUE per PASO 1 finding.
    """
    try:
        headers = {"Authorization": f"Bearer {get_token()}"}
        quote = _quote_seller_shipping(mla_id, item_data, headers, memo=_WEBHOOK_BRACKET_MEMO)
        if quote is None:
            return
        shipping = (item_data or {}).get("shipping") or {}
        row = _shipping_cost_row(mla_id, quote, shipping.get("logistic_type"), shipping.get("free_shipping"), source)
        with db_cursor() as cur:
            cur.execute(SHIPPING_COST_UPSERT_SQL.format(values=SHIPPING_COST_ROW_TEMPLATE), row)
        print(f"✅ shipping_cost {mla_id} upsert (source={source}, list_cost={quote['list_cost']}, "
              f"sale_price={quote['sale_price']})")
    except Exception as e:
        print(f"⚠️ shipping_cost {mla_id}: error {e}")



SHIPPING_RETRY_HOURS = 24
_shipping_failed_at = {}  # MLA -> when its cost could not be read; only in memory: a restart tries them again


def _stored_shipping_costs(cur, mlas, min_age_hours):
    """One query for ALL MLAs: (the ones stored less than `min_age_hours` ago, when each cost was stored)."""
    cur.execute(
        "SELECT mla_id, fetched_at, fetched_at > NOW() - (%s || ' hours')::interval "
        "FROM ml_seller_shipping_costs WHERE mla_id = ANY(%s) AND fetched_at IS NOT NULL",
        (min_age_hours, mlas),
    )
    rows = cur.fetchall()
    return {mla for mla, _, fresh in rows if fresh}, {mla: fetched_at for mla, fetched_at, _ in rows}


def _sweep_seller_shipping_costs(limit, dry_run, min_age_hours):
    """Background worker for /admin/sweep-shipping-costs.

    Uses a DEDICATED psycopg2 connection (DATABASE_ADMIN_URL) to bypass the app pool,
    plus batched queries (single skip-check, single cache read, execute_values UPSERTs)
    so the sweep has near-zero impact on pricing-app / webhook workloads.

    The MLAs without a cost go first, then the oldest ones; `limit` is how many it quotes, so small batches along the
    day go through all of them. One that failed waits `SHIPPING_RETRY_HOURS`. It stops at ML's first 429 and leaves
    those calls to the rest of the app.
    """
    import builtins, functools, sys
    print = functools.partial(builtins.print, file=sys.stderr, flush=True)
    conn = None
    try:
        # seller_id (single pool read, then we are done with the pool)
        with db_cursor() as cur:
            cur.execute("SELECT user_id FROM ml_tokens WHERE id = 1")
            row = cur.fetchone()
        if not row or row[0] is None:
            print("❌ sweep: ml_tokens.user_id ausente")
            _sweep_state["errors"] += 1
            _sweep_state["stopped"] = "no seller id"
            return
        seller_id = row[0]

        # dedicated DB connection — no pool contention
        admin_url = os.getenv("DATABASE_ADMIN_URL")
        if not admin_url:
            admin_url = os.getenv("DATABASE_URL")
            print("⚠️ sweep: DATABASE_ADMIN_URL not set, using DATABASE_URL (may be PgBouncer — execute_values can fail in transaction mode)")
        conn = psycopg2.connect(admin_url)
        conn.autocommit = False

        token = get_token()
        headers = {"Authorization": f"Bearer {token}"}

        # enumerate active MLAs via scan API (handles >1000 items)
        all_mlas = []
        scroll_id = None
        while True:
            params = {"status": "active", "search_type": "scan", "limit": 100}
            if scroll_id:
                params["scroll_id"] = scroll_id
            url = f"https://api.mercadolibre.com/users/{seller_id}/items/search"
            res = ml_api_get(url, headers=headers, params=params)
            if res.status_code == 429:
                print("⚠️ sweep: 429 de ML en la enumeración, corto acá")
                _sweep_state["rate_limited"] = True
                return
            if res.status_code != 200:
                print(f"❌ sweep: enumeración status={res.status_code}, abort")
                _sweep_state["errors"] += 1
                _sweep_state["stopped"] = f"enumeration answered {res.status_code}"
                return
            data_page = res.json()
            page = data_page.get("results") or []
            for entry in page:
                mla = entry if isinstance(entry, str) else (entry or {}).get("id")
                if mla:
                    all_mlas.append(mla)
            scroll_id = data_page.get("scroll_id")
            if not page or not scroll_id:
                break

        _sweep_state["total_enumerated"] = len(all_mlas)
        print(f"🔍 sweep: {len(all_mlas)} MLAs activos a procesar (dry_run={dry_run}, min_age_hours={min_age_hours})")

        fresh_set, stored_at = set(), {}
        if all_mlas:
            with conn.cursor() as cur:
                fresh_set, stored_at = _stored_shipping_costs(cur, all_mlas, min_age_hours)
            conn.commit()
            _sweep_state["skipped"] = len(fresh_set)
            print(f"🔍 sweep: {len(fresh_set)} MLAs fresh < {min_age_hours}h, skip")

        # Nothing is stored for the ones ML has no cost for: without this they would be first in every batch.
        retry_after = time.time() - min(min_age_hours, SHIPPING_RETRY_HOURS) * 3600
        failed = {m for m in all_mlas if _shipping_failed_at.get(m, 0) > retry_after} - fresh_set
        fresh_set |= failed
        _sweep_state["skipped"] = len(fresh_set)

        never_stored = [m for m in all_mlas if m not in stored_at and m not in failed]
        oldest_first = sorted((m for m in all_mlas if m in stored_at and m not in fresh_set), key=stored_at.get)
        to_process = never_stored + oldest_first
        if limit:
            to_process = to_process[:limit]

        if dry_run:
            _sweep_state["processed"] = len(to_process)
            print(f"✅ sweep dry_run: would process {len(to_process)}, skip {len(fresh_set)}")
            return

        # batch cache read: one query for ALL to_process MLAs
        cache = {}
        if to_process:
            resources = [f"/items/{m}" for m in to_process]
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT resource, extra_data->>'logistic_type', extra_data->>'free_shipping' "
                    "FROM ml_previews WHERE resource = ANY(%s)",
                    (resources,),
                )
                for resource, logistic, fs in cur.fetchall():
                    if not resource:
                        continue
                    parts = resource.split("/")
                    if len(parts) < 3:
                        continue
                    fs_bool = fs.lower() == "true" if fs is not None else None
                    cache[parts[2]] = (logistic, fs_bool)
            conn.commit()
            print(f"🔍 sweep: cache hit for {len(cache)}/{len(to_process)} MLAs (logistic_type/free_shipping)")

        # per-MLA ML call + buffered UPSERTs
        BATCH = 100
        buffer = []

        def _flush():
            if not buffer:
                return
            n = len(buffer)
            try:
                with conn.cursor() as cur:
                    execute_values(
                        cur,
                        SHIPPING_COST_UPSERT_SQL.format(values="%s"),
                        buffer,
                        template=SHIPPING_COST_ROW_TEMPLATE,
                        page_size=BATCH,
                    )
                conn.commit()
                buffer.clear()
            except Exception as flush_err:
                try:
                    conn.rollback()
                except Exception:
                    pass
                buffer.clear()
                print(f"❌ sweep: flush FAILED ({type(flush_err).__name__}: {flush_err}). Lost batch of {n} rows.")
                raise

        items = _items_for_shipping(to_process, headers)
        print(f"🔍 sweep: item data for {len(items)}/{len(to_process)} MLAs (price/listing_type/shipping)")
        memo = {}  # brackets shared by MLAs with the same seller, billable weight, listing and logistic type

        for mla_id in to_process:
            _sweep_state["last_mla"] = mla_id
            cached_logistic, cached_fs = cache.get(mla_id, (None, None))
            try:
                item = items.get(mla_id) or {"seller_id": seller_id, "shipping": {"logistic_type": cached_logistic}}
                item.setdefault("seller_id", seller_id)
                quote = _quote_seller_shipping(mla_id, item, headers, memo=memo, stop_on_429=True)
                if quote is None:
                    _shipping_failed_at[mla_id] = time.time()
                    _sweep_state["errors"] += 1
                    continue
                _shipping_failed_at.pop(mla_id, None)
                shipping = item.get("shipping") or {}
                fs = shipping.get("free_shipping")
                buffer.append(_shipping_cost_row(
                    mla_id, quote, shipping.get("logistic_type") or cached_logistic,
                    cached_fs if fs is None else fs, "sweep",
                ))
                _sweep_state["processed"] += 1
                if len(buffer) >= BATCH:
                    try:
                        _flush()
                    except Exception:
                        _sweep_state["errors"] += 1
                        _sweep_state["stopped"] = "a batch was not stored"
                        print(f"❌ sweep: aborting after flush failure. processed={_sweep_state['processed']}/{len(to_process)}")
                        return
                    print(f"🔍 sweep: batch flushed, processed={_sweep_state['processed']}/{len(to_process)}")
            except RateLimited:
                print(f"⚠️ sweep: 429 de ML en {mla_id}, corto acá. processed={_sweep_state['processed']}/{len(to_process)}")
                _sweep_state["rate_limited"] = True
                break
            except Exception as e:
                print(f"⚠️ shipping_cost {mla_id}: error {e}")
                _sweep_state["errors"] += 1

        try:
            _flush()
        except Exception:
            _sweep_state["errors"] += 1
            _sweep_state["stopped"] = "a batch was not stored"
        print(f"✅ sweep done: processed={_sweep_state['processed']} skipped={_sweep_state['skipped']} errors={_sweep_state['errors']} total={_sweep_state['total_enumerated']}")
    except Exception as e:
        print(f"❌ sweep crash: {e}")
        _sweep_state["errors"] += 1
        _sweep_state["stopped"] = f"crash: {type(e).__name__}"
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        _sweep_state["finished_at"] = datetime.now(ZoneInfo("UTC")).isoformat()
        _sweep_state["running"] = False


# Serializa el refresh. Al reiniciar el proceso cada worker tiene ACCESS_TOKEN
# en None y sale a refrescar a la vez. Eso no es solo trafico de mas: ML rota el
# refresh_token, asi que la primera respuesta invalida el refresh que las otras
# ya mandaron, y las perdedoras fallan o reintentan. Con /oauth/token lento y
# sin timeout, esa estampida deja a todos los workers colgados y el sintoma es
# justo el observado: las rutas que no salen a ML responden al instante y todo
# lo que necesita token no responde nunca.
_token_refresh_lock = threading.Lock()


def refresh_token():
    global ACCESS_TOKEN, EXPIRATION

    with _token_refresh_lock:
        # Doble chequeo: si otro worker refresco mientras esperabamos el lock,
        # el token ya sirve y no hay que gastar otro refresh (ni rotar el de el).
        if ACCESS_TOKEN is not None and time.time() < EXPIRATION:
            return

        # worker_preview and worker_promos run this same code: the lock is in the database, not in the process.
        with db_cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(7310424)")
            tok = load_token_from_db() or {}
            if tok.get("access_token") and time.time() < tok.get("expires_epoch", 0):
                ACCESS_TOKEN, EXPIRATION = tok["access_token"], tok["expires_epoch"]
                return
            _refresh_token_locked()


def _refresh_token_locked():
    global ACCESS_TOKEN, EXPIRATION

    tok = load_token_from_db() or {}
    refresh = tok.get("refresh_token") or ML_REFRESH_TOKEN
    if not refresh:
        raise Exception("❌ No hay refresh_token ni en DB ni en variables de entorno")

    url = "https://api.mercadolibre.com/oauth/token"
    payload = {
        "grant_type": "refresh_token",
        "client_id": ML_CLIENT_ID,
        "client_secret": ML_CLIENT_SECRET,
        "refresh_token": refresh
    }

    response = requests.post(url, data=payload, timeout=ML_HTTP_TIMEOUT)
    data = response.json()

    if "access_token" in data:
        # persistimos en DB (incluye refresh nuevo si ML lo manda)
        save_token_to_db(data)

        ACCESS_TOKEN = data["access_token"]
        EXPIRATION = time.time() + int(data.get("expires_in", 0)) - 60
        print("✅ Nuevo access_token obtenido (DB).")
    else:
        print("❌ Error al refrescar token:", data)
        raise Exception("No se pudo refrescar el access_token")
        
def get_token():
    global ACCESS_TOKEN, EXPIRATION

    # si en memoria está vencido, mirá DB
    if ACCESS_TOKEN is None or time.time() >= EXPIRATION:
        tok = load_token_from_db()
        if tok and tok.get("access_token") and time.time() < tok.get("expires_epoch", 0):
            ACCESS_TOKEN = tok["access_token"]
            EXPIRATION = tok["expires_epoch"]
            return ACCESS_TOKEN

        # DB no sirve o está vencido => refrescar
        refresh_token()

    return ACCESS_TOKEN

def _fmt_ars(val):
    try:
        n = float(val)
        s = f"{n:,.2f}"
        # Formato es-AR: miles con punto y decimales con coma
        return "$" + s.replace(",", "X").replace(".", ",").replace("X", ".")
    except:
        return "—" if val in (None, "") else str(val)

def render_json_as_html(data):
    if isinstance(data, dict):
        rows = []
        for k, v in data.items():
            rows.append(
                f"<tr>"
                f"<th scope='row' class='table-dark'>{k}</th>"
                f"<td>{render_json_as_html(v)}</td>"
                f"</tr>"
            )
        return "<table class='table table-dark table-bordered table-sm table-hover'>" + "".join(rows) + "</table>"

    elif isinstance(data, list):
        rows = []
        for i, item in enumerate(data):
            rows.append(
                f"<tr>"
                f"<th scope='row' class='table-dark'>[{i}]</th>"
                f"<td>{render_json_as_html(item)}</td>"
                f"</tr>"
            )
        return "<table class='table table-dark table-bordered table-sm table-hover'>" + "".join(rows) + "</table>"

    else:
        return f"<span class='text-light'>{str(data)}</span>"

def _extract_cancel_detail(order_data: dict):
    """Devuelve (motivo, solicitado_por) de una orden cancelada.

    ML expone el detalle de cancelación en `cancel_detail` (formato nuevo) o,
    en respuestas viejas, en `status_detail`. Soportamos ambos defensivamente.
    """
    detail = order_data.get("cancel_detail") or order_data.get("status_detail") or {}
    if isinstance(detail, dict):
        description = detail.get("description") or detail.get("code")
        requested_by = detail.get("requested_by") or detail.get("group")
        return description, requested_by
    return (str(detail) if detail else None), None


def _store_cancelled_order(order_data: dict):
    """Upsert de una orden cancelada en ml_cancelled_orders.

    Tabla dedicada en la base mlwebhook que pricing-app consulta cross-DB.
    Idempotente por order_id (un mismo webhook puede llegar varias veces).
    """
    order_id = order_data.get("id")
    if order_id is None:
        return

    status_detail, cancelled_by = _extract_cancel_detail(order_data)
    buyer = order_data.get("buyer") or {}
    seller = order_data.get("seller") or {}

    items = []
    for oi in order_data.get("order_items") or []:
        item = oi.get("item") or {}
        items.append({
            "item_id": item.get("id"),
            "seller_sku": item.get("seller_sku") or item.get("seller_custom_field"),
            "title": item.get("title"),
            "quantity": oi.get("quantity"),
            "unit_price": oi.get("unit_price"),
        })

    with db_cursor() as cur:
        cur.execute("""
            INSERT INTO ml_cancelled_orders (
                order_id, pack_id, status, status_detail, cancelled_by,
                date_created, date_closed, total_amount, currency_id,
                buyer_id, buyer_nickname, seller_id, items, payload, updated_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
            ON CONFLICT (order_id) DO UPDATE SET
                pack_id = EXCLUDED.pack_id,
                status = EXCLUDED.status,
                status_detail = EXCLUDED.status_detail,
                cancelled_by = EXCLUDED.cancelled_by,
                date_created = EXCLUDED.date_created,
                date_closed = EXCLUDED.date_closed,
                total_amount = EXCLUDED.total_amount,
                currency_id = EXCLUDED.currency_id,
                buyer_id = EXCLUDED.buyer_id,
                buyer_nickname = EXCLUDED.buyer_nickname,
                seller_id = EXCLUDED.seller_id,
                items = EXCLUDED.items,
                payload = EXCLUDED.payload,
                updated_at = NOW();
        """, (
            order_id,
            order_data.get("pack_id"),
            order_data.get("status"),
            status_detail,
            cancelled_by,
            order_data.get("date_created"),
            order_data.get("date_closed"),
            order_data.get("total_amount"),
            order_data.get("currency_id"),
            buyer.get("id"),
            buyer.get("nickname"),
            seller.get("id"),
            Json(items),
            Json(order_data),
        ))


def fetch_and_store_preview(resource: str):
    try:
        # Segunda puerta a la misma exfiltracion: el resource llega crudo desde
        # POST /webhook, que no valida nada. Se valida ANTES de pedir el token
        # para que un resource hostil no llegue nunca a tener credencial cerca.
        ml_url, motivo = build_ml_api_url(resource)
        if ml_url is None:
            print(f"⛔ PREVIEW RESOURCE RECHAZADO motivo={motivo} resource={resource!r}")
            return

        token = get_token()
        headers = {"Authorization": f"Bearer {token}"}

        preview = {"resource": resource}
        extra_data = {}

        # ----- SHIPMENTS -----
        if resource.startswith("/shipments/"):
            res_ship = ml_api_get(ml_url, headers=headers)
            ship_data = res_ship.json()

            # item principal del envío
            ship_items = ship_data.get("shipping_items") or []
            first_item = ship_items[0] if ship_items else {}
            item_desc = first_item.get("description", "")
            item_id = first_item.get("id", "")

            # destino
            recv = ship_data.get("receiver_address") or {}
            dest_city = recv.get("city", {}).get("name", "")
            dest_state = recv.get("state", {}).get("name", "")

            # shipping option
            ship_opt = ship_data.get("shipping_option") or {}
            eta = (ship_opt.get("estimated_delivery_time") or {}).get("date")

            preview.update({
                "title": item_desc,
                "status": ship_data.get("status"),
            })

            # shipping_method_id: identifica método de envío (ej: "515282" = Turbo)
            raw_method_id = ship_opt.get("shipping_method_id") if isinstance(ship_opt, dict) else None
            shipping_method_id = str(raw_method_id) if raw_method_id is not None else None

            # tags: lista de etiquetas del shipment (ej: ["turbo"])
            raw_tags = ship_data.get("tags")
            ship_tags = raw_tags if isinstance(raw_tags, list) else []

            # status_history: fechas reales de envío/entrega (para detectar demoras en turbos)
            status_history = ship_data.get("status_history") or {}

            extra_data = {
                "substatus": ship_data.get("substatus"),
                "item_id": item_id,
                "logistic_type": ship_data.get("logistic_type"),
                "shipping_method": ship_opt.get("name"),
                "shipping_method_id": shipping_method_id,
                "tags": ship_tags,
                "destination_city": dest_city,
                "destination_state": dest_state,
                "destination_lat": recv.get("latitude"),
                "destination_lng": recv.get("longitude"),
                "estimated_delivery": eta,
                "order_id": ship_data.get("order_id"),
                "tracking_number": ship_data.get("tracking_number"),
                "receiver_name": recv.get("receiver_name"),
                "date_delivered": status_history.get("date_delivered"),
                "date_shipped": status_history.get("date_shipped"),
            }

        # ----- ITEMS / PRICE_TO_WIN -----
        elif resource.endswith("/price_to_win"):
            item_id = resource.split("/")[2]

            # consulta 1: datos básicos del item (trae catalog_product_id)
            res_item = ml_api_get(f"https://api.mercadolibre.com/items/{item_id}", headers=headers)
            item_data = res_item.json()

            catalog_product_id = item_data.get("catalog_product_id")
            brand_name = next(
                (a.get("value_name") for a in item_data.get("attributes", []) if a.get("id") == "BRAND"),
                ""
            )
            shipping = item_data.get("shipping") or {}

            preview.update({
                "title": item_data.get("title", ""),
                "thumbnail": item_data.get("thumbnail", ""),
                "currency_id": item_data.get("currency_id", ""),
                "permalink": item_data.get("permalink", ""),
                "catalog_product_id": catalog_product_id,
                "brand": brand_name,
            })

            # sale_terms: extraer ALL_METHODS_REBATE_PRICE
            rebate_term = next(
                (t for t in item_data.get("sale_terms") or [] if t.get("id") == "ALL_METHODS_REBATE_PRICE"),
                {}
            )
            rebate_value_name = rebate_term.get("value_name")
            rebate_value_struct_number = (rebate_term.get("value_struct") or {}).get("number")
            # values es un array, tomar el primero si existe
            rebate_values_first = (rebate_term.get("values") or [{}])[0] if rebate_term.get("values") else {}
            rebate_values_name = rebate_values_first.get("name")
            rebate_values_struct_number = (rebate_values_first.get("struct") or {}).get("number")

            # precio de rebate: preferir value_struct.number, fallback a values[0].struct.number
            rebate_price = rebate_value_struct_number or rebate_values_struct_number
            free_shipping = shipping.get("free_shipping")
            free_shipping_error = False
            if free_shipping and rebate_price is not None:
                try:
                    free_shipping_error = float(rebate_price) < FREE_SHIPPING_MIN_PRICE
                except (ValueError, TypeError):
                    pass

            extra_data = {
                "logistic_type": shipping.get("logistic_type"),
                "free_shipping": free_shipping,
                "shipping_mode": shipping.get("mode"),
                "shipping_tags": shipping.get("tags") or [],
                "rebate_value_name": rebate_value_name,
                "rebate_value_struct_number": rebate_value_struct_number,
                "rebate_values_name": rebate_values_name,
                "rebate_values_struct_number": rebate_values_struct_number,
                "free_shipping_error": free_shipping_error,
            }

            # opportunistic: refresh seller shipping cost for this MLA (best-effort)
            _upsert_seller_shipping_cost(item_id, item_data, source="webhook")

            # consulta 2: price_to_win
            res_ptw = ml_api_get(f"https://api.mercadolibre.com/items/{item_id}/price_to_win?version=v2", headers=headers)
            ptw_data = res_ptw.json()

            winner_id = (ptw_data.get("winner") or {}).get("item_id")
            winner_price = (ptw_data.get("winner") or {}).get("price")
            current_price = ptw_data.get("current_price")

            preview.update({
                "price": current_price,
                "status": ptw_data.get("status"),
                "winner": winner_id,
                "winner_price": winner_price,
            })

            # campos de preview listos para el frontend
            if catalog_product_id and winner_id:
                winner_url = f"https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{winner_id}"
            else:
                winner_url = None

            preview["winner_url"] = winner_url
            preview["winner_price_fmt"] = _fmt_ars(winner_price)
            if winner_url:
                preview["winner_line_html"] = (
                    f'🏆 Ganador: <a href="{winner_url}" target="_blank" rel="noopener noreferrer">{winner_id}</a>'
                    f' — {_fmt_ars(winner_price)}'
                )
            else:
                preview["winner_line_html"] = (
                    f'🏆 Ganador: {winner_id or "—"}'
                    f' — {_fmt_ars(winner_price)}'
                )

        # ----- ITEMS COMUNES -----
        elif resource.startswith("/items/"):
            res_item = ml_api_get(ml_url, headers=headers)
            item_data = res_item.json()

            brand_name = next(
                (a.get("value_name") for a in item_data.get("attributes", []) if a.get("id") == "BRAND"),
                ""
            )
            shipping = item_data.get("shipping") or {}

            preview.update({
                "title": item_data.get("title", ""),
                "thumbnail": item_data.get("thumbnail", ""),
                "currency_id": item_data.get("currency_id", ""),
                "price": item_data.get("price"),
                "permalink": item_data.get("permalink", ""),
                "catalog_product_id": item_data.get("catalog_product_id"),
                "brand": brand_name,
            })

            # sale_terms: extraer ALL_METHODS_REBATE_PRICE
            rebate_term = next(
                (t for t in item_data.get("sale_terms") or [] if t.get("id") == "ALL_METHODS_REBATE_PRICE"),
                {}
            )
            rebate_value_name = rebate_term.get("value_name")
            rebate_value_struct_number = (rebate_term.get("value_struct") or {}).get("number")
            rebate_values_first = (rebate_term.get("values") or [{}])[0] if rebate_term.get("values") else {}
            rebate_values_name = rebate_values_first.get("name")
            rebate_values_struct_number = (rebate_values_first.get("struct") or {}).get("number")

            rebate_price = rebate_value_struct_number or rebate_values_struct_number
            free_shipping = shipping.get("free_shipping")
            free_shipping_error = False
            if free_shipping and rebate_price is not None:
                try:
                    free_shipping_error = float(rebate_price) < FREE_SHIPPING_MIN_PRICE
                except (ValueError, TypeError):
                    pass

            extra_data = {
                "logistic_type": shipping.get("logistic_type"),
                "free_shipping": free_shipping,
                "shipping_mode": shipping.get("mode"),
                "shipping_tags": shipping.get("tags") or [],
                "rebate_value_name": rebate_value_name,
                "rebate_value_struct_number": rebate_value_struct_number,
                "rebate_values_name": rebate_values_name,
                "rebate_values_struct_number": rebate_values_struct_number,
                "free_shipping_error": free_shipping_error,
            }

            # opportunistic: refresh seller shipping cost for this MLA (best-effort)
            _mla_for_cost = item_data.get("id") or resource.split("/")[-1]
            _upsert_seller_shipping_cost(_mla_for_cost, item_data, source="webhook")

        # ----- CLAIMS (post-purchase) -----
        elif resource.startswith("/post-purchase/v1/claims/"):
            # Extraer claim_id del resource
            # resource viene como: /post-purchase/v1/claims/5281510459
            claim_id = resource.rstrip("/").split("/")[-1]

            # 1) GET claim principal
            res_claim = ml_api_get(
                f"https://api.mercadolibre.com/post-purchase/v1/claims/{claim_id}",
                headers=headers,
            )
            claim_data = res_claim.json() if res_claim.status_code == 200 else {}

            # 2) GET detail (problema legible, título, responsable, due_date)
            claim_detail = {}
            try:
                res_detail = ml_api_get(
                    f"https://api.mercadolibre.com/post-purchase/v1/claims/{claim_id}/detail",
                    headers=headers,
                )
                if res_detail.status_code == 200:
                    claim_detail = res_detail.json()
            except Exception:
                pass

            # 3) GET reason detail (texto legible del motivo exacto)
            reason_id = claim_data.get("reason_id", "")
            reason_data = {}
            try:
                if reason_id:
                    res_reason = ml_api_get(
                        f"https://api.mercadolibre.com/post-purchase/v1/claims/reasons/{reason_id}",
                        headers=headers,
                    )
                    if res_reason.status_code == 200:
                        reason_data = res_reason.json()
            except Exception:
                pass

            # reason_id → categoría legible (PNR / PDD / CS) como fallback
            if reason_id.startswith("PNR"):
                reason_category = "Producto No Recibido"
            elif reason_id.startswith("PDD"):
                reason_category = "Producto Diferente o Defectuoso"
            elif reason_id.startswith("CS"):
                reason_category = "Compra Cancelada"
            else:
                reason_category = reason_id

            # reason_data.detail es el texto EXACTO: "El producto llegó roto o con piezas dañadas"
            reason_detail = reason_data.get("detail") or ""
            reason_name = reason_data.get("name") or ""
            reason_label = reason_detail or reason_category

            # Resoluciones esperadas y triage del engine de ML
            reason_settings = reason_data.get("settings") or {}
            expected_resolutions = reason_settings.get("expected_resolutions") or []
            triage_tags = reason_settings.get("rules_engine_triage") or []

            # Título para preview: reason_detail > detail.problem > reason_category
            detail_problem = claim_detail.get("problem") or ""
            preview_title = reason_detail or detail_problem or reason_category or f"Reclamo #{claim_id}"

            # Players: extraer buyer y seller info
            players = claim_data.get("players") or []
            complainant = next((p for p in players if p.get("role") == "complainant"), {})
            respondent = next((p for p in players if p.get("role") == "respondent"), {})

            # Acciones pendientes del seller (respondent)
            seller_actions = respondent.get("available_actions") or []
            mandatory_actions = [a for a in seller_actions if a.get("mandatory")]
            nearest_due_date = None
            for a in seller_actions:
                dd = a.get("due_date")
                if dd and (nearest_due_date is None or dd < nearest_due_date):
                    nearest_due_date = dd

            # Resolution (si cerrado)
            resolution = claim_data.get("resolution") or {}

            preview.update({
                "title": preview_title,
                "status": claim_data.get("status"),
            })

            extra_data = {
                "claim_id": claim_data.get("id"),
                "claim_type": claim_data.get("type"),
                "claim_stage": claim_data.get("stage"),
                "claim_version": claim_data.get("claim_version"),
                "resource_type": claim_data.get("resource"),
                "resource_id": claim_data.get("resource_id"),
                "reason_id": reason_id,
                "reason_category": reason_category,
                "reason_label": reason_label,
                "reason_name": reason_name,
                "reason_detail": reason_detail,
                "expected_resolutions": expected_resolutions,
                "triage_tags": triage_tags,
                "fulfilled": claim_data.get("fulfilled"),
                "quantity_type": claim_data.get("quantity_type"),
                "claimed_quantity": claim_data.get("claimed_quantity"),
                # Players
                "complainant_user_id": complainant.get("user_id"),
                "complainant_type": complainant.get("type"),
                "respondent_user_id": respondent.get("user_id"),
                "respondent_type": respondent.get("type"),
                # Acciones del seller
                "seller_actions": [a.get("action") for a in seller_actions],
                "mandatory_actions": [a.get("action") for a in mandatory_actions],
                "nearest_due_date": nearest_due_date,
                # Detail legible
                "detail_title": claim_detail.get("title"),
                "detail_description": claim_detail.get("description"),
                "detail_problem": detail_problem,
                "action_responsible": claim_detail.get("action_responsible"),
                "detail_due_date": claim_detail.get("due_date"),
                # Resolución (si existe)
                "resolution_reason": resolution.get("reason"),
                "resolution_date": resolution.get("date_created"),
                "resolution_benefited": resolution.get("benefited"),
                "resolution_closed_by": resolution.get("closed_by"),
                "resolution_coverage": resolution.get("applied_coverage"),
                # Fechas
                "date_created": claim_data.get("date_created"),
                "last_updated": claim_data.get("last_updated"),
                "site_id": claim_data.get("site_id"),
            }

        # ----- ORDERS -----
        elif resource.startswith("/orders/"):
            res_order = ml_api_get(ml_url, headers=headers)
            order_data = res_order.json()

            order_id = order_data.get("id")
            order_status = order_data.get("status")
            order_items = order_data.get("order_items") or []
            first_item = (order_items[0].get("item") if order_items else {}) or {}
            item_title = first_item.get("title") or ""

            preview.update({
                "title": item_title or f"Orden #{order_id}",
                "status": order_status,
            })

            extra_data = {
                "order_id": order_id,
                "pack_id": order_data.get("pack_id"),
                "total_amount": order_data.get("total_amount"),
                "currency_id": order_data.get("currency_id"),
                "date_created": order_data.get("date_created"),
                "date_closed": order_data.get("date_closed"),
            }

            # Persistir cancelaciones en tabla dedicada para que pricing-app
            # las consulte cross-DB. Best-effort: no romper el preview si falla.
            if order_status == "cancelled":
                try:
                    _store_cancelled_order(order_data)
                except Exception as e:
                    print(f"⚠️ No se pudo persistir cancelación de {resource}:", e)

        # ----- CUALQUIER OTRO TOPIC (no romper) -----
        else:
            try:
                res_generic = ml_api_get(ml_url, headers=headers)
                generic_data = res_generic.json()
                preview["title"] = generic_data.get("title") or generic_data.get("name") or ""
                preview["status"] = generic_data.get("status")
            except Exception:
                pass

        # --- Persistir preview + extra_data ---
        with db_cursor() as cur:
            cur.execute("""
                INSERT INTO ml_previews (resource, title, price, currency_id, thumbnail, winner, winner_price, status, brand, extra_data, last_updated)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                ON CONFLICT (resource) DO UPDATE SET
                    title = EXCLUDED.title,
                    price = EXCLUDED.price,
                    currency_id = EXCLUDED.currency_id,
                    thumbnail = EXCLUDED.thumbnail,
                    winner = EXCLUDED.winner,
                    winner_price = EXCLUDED.winner_price,
                    status = EXCLUDED.status,
                    brand = EXCLUDED.brand,
                    extra_data = EXCLUDED.extra_data,
                    last_updated = NOW();
            """, (
                preview["resource"],
                preview.get("title"),
                preview.get("price"),
                preview.get("currency_id"),
                preview.get("thumbnail"),
                preview.get("winner"),
                preview.get("winner_price"),
                preview.get("status"),
                preview.get("brand"),
                Json(extra_data),
            ))
            

        # ── SSE notifications (best-effort, per resource type) ──
        if resource.startswith("/shipments/"):
            sse_notify("shipments:webhook", {
                "resource": resource,
                "status": preview.get("status"),
            })
        elif resource.startswith("/items/"):
            # Notify free-shipping channel when items change
            # (FreeShippingBadge will re-fetch the count)
            if extra_data.get("free_shipping_error") is not None:
                sse_notify("free-shipping:count", {
                    "resource": resource,
                    "free_shipping_error": extra_data.get("free_shipping_error"),
                })
        elif resource.startswith("/post-purchase/v1/claims/"):
            sse_notify("claims:updated", {
                "resource": resource,
                "status": preview.get("status"),
                "claim_id": extra_data.get("claim_id"),
            })

        print("🔍 Preview generado:", preview)
        return preview

    except Exception as e:
        print(f"❌ Error obteniendo preview de {resource}:", e)
        return {"resource": resource, "title": "Error"}


    
def render_ml_view(resource, data):
    html_parts = []

    # -------------------------------
    # Caso: /price_to_win
    # -------------------------------
    if "/price_to_win" in resource:
        item_id = data.get("item_id")
        catalog_product_id = data.get("catalog_product_id")
        
        if not catalog_product_id:
            # Aviso en el HTML
            html_parts.append(
                "<div class='alert alert-secondary' role='alert'>"
                "<h4>📦 El MLA no es una publicación de catálogo</h4>"
                "<h5>Mostrando datos del Producto</h5>"
                "</div>"
            )

            try:
                token = get_token()
                res_item = ml_api_get(
                    f"https://api.mercadolibre.com/items/{item_id}",
                    headers={"Authorization": f"Bearer {token}"}
                )
                item_data = res_item.json()

                permalink = item_data.get("permalink")
                if item_id and permalink:
                    html_parts.append(make_item_card(item_id, permalink, item_data))

                # 👇 Agregar también el JSON del item
                html_parts.append(render_json_as_html(item_data))

            except Exception as e:
                html_parts.append(
                    f"<div class='alert alert-danger'>❌ Error al cargar datos del item: {e}</div>"
                )

            # 👈 ahora SÍ cortamos acá, porque ya mostramos card + json
            return "".join(html_parts)
        winner = data.get("winner", {}) or {}
        winner_id = winner.get("item_id")
        current_price = data.get("current_price")
        winner_price = winner.get("price")
        status = data.get("status")
        competitors_sharing = data.get("competitors_sharing_first_place", 0)
        competitors_label = "Competidor" if competitors_sharing == 1 else "Competidores"

        # Card de producto (similar a /items común)
        if item_id and catalog_product_id:
            ml_url = f"https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{item_id}"
            html_parts.append(make_item_card(item_id, ml_url))

        # Alerts
        if item_id == winner_id:
            html_parts.append("<div class='alert alert-success' role='alert'>🎉 Estás Ganando el Catálogo!</div>")

        if current_price and winner_price and current_price > winner_price:
            diff = current_price - winner_price
            html_parts.append(f"<div class='alert alert-danger' role='alert'>🚫 Estás perdiendo el catálogo por ${diff}</div>")

        if status == "sharing_first_place":
            html_parts.append(f"<div class='alert alert-warning' role='alert'>⚠️ Estás compartiendo el primer lugar con {competitors_sharing} {competitors_label}.</div>")

        def _fmt_money(val):
            try:
                # acepta str o número y lo muestra sin decimales
                return f"{data.get('currency_id','') } {int(round(float(val))):,}".replace(",", ".")
            except Exception:
                return val if val is not None else "—"

        def _render_boosts_list(boost_list):
            if not boost_list:
                return "<em>Sin boosts</em>"
            lis = []
            for b in boost_list:
                st = (b or {}).get("status")
                icon = "🟢" if st == "boosted" else ("⚪" if st in ("opportunity", None) else "🟠")
                desc = (b or {}).get("description") or (b or {}).get("id") or "—"
                lis.append(f"<li class='mb-1'>{icon} {desc} <small class='text-muted'>({st or '—'})</small></li>")
            return "<ul class='mb-0 ps-3'>" + "".join(lis) + "</ul>"

        # Datos del propio item
        price_to_win_val = data.get("price_to_win")
        boosts_self = data.get("boosts", [])
        visit_share = data.get("visit_share") or "—"
        consistent = data.get("consistent")
        comp_share = data.get("competitors_sharing_first_place")
        comp_share_txt = "—" if comp_share in (None, "", []) else comp_share

        # Datos del ganador
        winner_boosts = winner.get("boosts", [])

        html_parts.append(f"""
        <div class="row g-3 mt-2">
          <!-- Tu publicación -->
          <div class="col-md-6">
            <div class="card bg-dark text-light border-info h-100">
              <div class="card-header">📦 Tu publicación</div>
              <div class="card-body">
                <div class="d-flex justify-content-between flex-wrap">
                  <div><strong>Item ID:</strong> {f'<a href="https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{item_id}" target="_blank" rel="noopener noreferrer">{item_id}</a>' if (catalog_product_id and item_id) else (item_id or "—")}</div>
                  <div><strong>Estado:</strong> {status or "—"}</div>
                </div>
                <div class="mt-2">
                  <div><strong>Precio actual:</strong> {_fmt_money(current_price)}</div>
                  <div><strong>Price to win:</strong> {_fmt_money(price_to_win_val)}</div>
                </div>
                <div class="mt-2 d-flex justify-content-between flex-wrap">
                  <div><strong>Consistente:</strong> {"✅ Sí" if consistent else "❌ No"}</div>
                  <div><strong>Visit share:</strong> {visit_share}</div>
                  <div><strong>Competidores en 1º lugar:</strong> {comp_share_txt}</div>
                </div>
                <hr>
                <h6 class="mb-2">Boosts</h6>
                {_render_boosts_list(boosts_self)}
              </div>
            </div>
          </div>

          <!-- Ganador -->
          <div class="col-md-6">
            <div class="card bg-dark text-light border-success h-100">
              <div class="card-header">🏆 Ganador</div>
              <div class="card-body">
                <div class="d-flex justify-content-between flex-wrap">
                  <div><strong>Item ID:</strong> {f'<a href="https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{winner_id}" target="_blank" rel="noopener noreferrer">{winner_id}</a>' if (catalog_product_id and winner_id) else (winner_id or "—")}</div>
                  <div><strong>Precio:</strong> {_fmt_money(winner_price)}</div>
                </div>
                <hr>
                <h6 class="mb-2">Boosts</h6>
                {_render_boosts_list(winner_boosts)}
              </div>
            </div>
          </div>
        </div>
        """)    

        return "".join(html_parts)


    # -------------------------------
    # Caso: /items común
    # -------------------------------
    elif resource.startswith("/items/MLA"):
        item_id = data.get("id")
        permalink = data.get("permalink")
        catalog_product_id = data.get("catalog_product_id")
        ml_url = None
        if item_id and catalog_product_id:
            ml_url = f"https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{item_id}"
        elif item_id:
            ml_url = permalink

        if item_id and ml_url:
            html_parts.append(make_item_card(item_id, ml_url, data))

    # -------------------------------
    # Caso: /post-purchase/v1/claims/
    # -------------------------------
    elif resource.startswith("/post-purchase/v1/claims/"):
        claim_id = resource.rstrip("/").split("/")[-1]

        try:
            token = get_token()
            headers = {"Authorization": f"Bearer {token}"}

            # GET claim principal
            res_claim = ml_api_get(
                f"https://api.mercadolibre.com/post-purchase/v1/claims/{claim_id}",
                headers=headers,
            )
            claim = res_claim.json() if res_claim.status_code == 200 else data

            # GET detail
            claim_detail = {}
            try:
                res_detail = ml_api_get(
                    f"https://api.mercadolibre.com/post-purchase/v1/claims/{claim_id}/detail",
                    headers=headers,
                )
                if res_detail.status_code == 200:
                    claim_detail = res_detail.json()
            except Exception:
                pass

            # Parsear datos clave
            status = claim.get("status", "—")
            stage = claim.get("stage", "—")
            claim_type = claim.get("type", "—")
            reason_id = claim.get("reason_id", "")
            resource_type = claim.get("resource", "—")
            resource_id = claim.get("resource_id", "—")
            fulfilled = claim.get("fulfilled")
            quantity_type = claim.get("quantity_type", "—")
            claimed_qty = claim.get("claimed_quantity", "—")

            # GET reason detail (motivo exacto legible)
            reason_data = {}
            try:
                if reason_id:
                    res_reason = ml_api_get(
                        f"https://api.mercadolibre.com/post-purchase/v1/claims/reasons/{reason_id}",
                        headers=headers,
                    )
                    if res_reason.status_code == 200:
                        reason_data = res_reason.json()
            except Exception:
                pass

            reason_detail_text = reason_data.get("detail") or ""
            reason_name = reason_data.get("name") or ""
            reason_settings = reason_data.get("settings") or {}
            expected_resolutions = reason_settings.get("expected_resolutions") or []
            triage_tags = reason_settings.get("rules_engine_triage") or []

            # Reason category (fallback genérico) + icon
            if reason_id.startswith("PNR"):
                reason_category = "Producto No Recibido"
                reason_icon = "📦❌"
            elif reason_id.startswith("PDD"):
                reason_category = "Producto Diferente o Defectuoso"
                reason_icon = "🔧"
            elif reason_id.startswith("CS"):
                reason_category = "Compra Cancelada"
                reason_icon = "🚫"
            else:
                reason_category = reason_id
                reason_icon = "📋"

            # reason_detail_text es el texto EXACTO del comprador, mucho más útil
            reason_label = reason_detail_text or reason_category

            # Status badge
            if status == "opened":
                status_badge = "<span class='badge bg-warning text-dark'>⏳ Abierto</span>"
            elif status == "closed":
                status_badge = "<span class='badge bg-secondary'>✅ Cerrado</span>"
            else:
                status_badge = f"<span class='badge bg-info'>{status}</span>"

            # Stage badge
            stage_colors = {
                "claim": ("bg-primary", "Reclamo"),
                "dispute": ("bg-danger", "Disputa / Mediación"),
                "recontact": ("bg-warning text-dark", "Recontacto"),
                "stale": ("bg-secondary", "Estancado"),
                "none": ("bg-dark", "N/A"),
            }
            sc, sl = stage_colors.get(stage, ("bg-info", stage))
            stage_badge = f"<span class='badge {sc}'>{sl}</span>"

            # Type badge
            type_labels = {
                "mediations": "Mediación",
                "return": "Devolución",
                "fulfillment": "Fulfillment",
                "ml_case": "Caso ML",
                "cancel_sale": "Cancelación (vendedor)",
                "cancel_purchase": "Cancelación (comprador)",
                "change": "Cambio",
                "service": "Servicio",
            }
            type_label = type_labels.get(claim_type, claim_type)

            # Players
            players = claim.get("players") or []
            complainant = next((p for p in players if p.get("role") == "complainant"), {})
            respondent = next((p for p in players if p.get("role") == "respondent"), {})

            # Acciones del seller
            seller_actions = respondent.get("available_actions") or []
            actions_html = ""
            if seller_actions:
                action_items = []
                for a in seller_actions:
                    action_name = a.get("action", "—")
                    mandatory = a.get("mandatory", False)
                    due = a.get("due_date", "")
                    icon = "🔴" if mandatory else "🟡"
                    due_str = f" <small class='text-muted'>vence: {due}</small>" if due else ""
                    action_items.append(f"<li class='mb-1'>{icon} <code>{action_name}</code>{' <span class=\"badge bg-danger\">obligatoria</span>' if mandatory else ''}{due_str}</li>")
                actions_html = f"<ul class='mb-0 ps-3'>{''.join(action_items)}</ul>"
            else:
                actions_html = "<em class='text-muted'>Sin acciones pendientes</em>"

            # Detail card
            detail_problem = claim_detail.get("problem", "")
            detail_title = claim_detail.get("title", "")
            detail_desc = claim_detail.get("description", "")
            action_responsible = claim_detail.get("action_responsible", "")
            detail_due = claim_detail.get("due_date", "")

            responsible_labels = {
                "seller": "🏪 Vendedor",
                "buyer": "🛒 Comprador",
                "mediator": "⚖️ Mercado Libre",
            }
            responsible_str = responsible_labels.get(action_responsible, action_responsible)

            # Resolution
            resolution = claim.get("resolution") or {}
            resolution_html = ""
            if resolution:
                res_reason = resolution.get("reason", "—")
                res_date = resolution.get("date_created", "—")
                res_benefited = ", ".join(resolution.get("benefited") or ["—"])
                res_closed_by = resolution.get("closed_by", "—")
                res_coverage = resolution.get("applied_coverage")
                coverage_str = "✅ Sí" if res_coverage else "❌ No" if res_coverage is not None else "—"
                resolution_html = f"""
                <div class="card bg-dark text-light border-success mt-3">
                  <div class="card-header">📋 Resolución</div>
                  <div class="card-body">
                    <div class="row">
                      <div class="col-md-6"><strong>Motivo:</strong> <code>{res_reason}</code></div>
                      <div class="col-md-6"><strong>Fecha:</strong> {res_date}</div>
                    </div>
                    <div class="row mt-2">
                      <div class="col-md-4"><strong>Beneficiado:</strong> {res_benefited}</div>
                      <div class="col-md-4"><strong>Cerrado por:</strong> {res_closed_by}</div>
                      <div class="col-md-4"><strong>Cobertura ML:</strong> {coverage_str}</div>
                    </div>
                  </div>
                </div>
                """

            # Order link (si el resource es una orden)
            resource_link = ""
            if resource_type == "order" and resource_id:
                resource_link = f"<a href='/api/ml/render?resource=/orders/{resource_id}' target='_blank' class='text-info'>Ver orden #{resource_id}</a>"
            elif resource_type == "shipment" and resource_id:
                resource_link = f"<a href='/api/ml/render?resource=/shipments/{resource_id}' target='_blank' class='text-info'>Ver envío #{resource_id}</a>"
            else:
                resource_link = f"<code>{resource_type}: {resource_id}</code>"

            html_parts.append(f"""
            <div class="mb-3">
              <h3>{reason_icon} Reclamo #{claim.get('id', claim_id)}</h3>
              <div class="d-flex gap-2 flex-wrap mb-3">
                {status_badge} {stage_badge}
                <span class="badge bg-info">{type_label}</span>
              </div>
            </div>

            {'<div class="alert alert-danger border-0"><h5 class="mb-1">' + reason_icon + ' ' + reason_detail_text + '</h5><small class="text-muted">' + reason_category + ' — ' + reason_id + '</small></div>' if reason_detail_text else ('<div class="alert alert-warning"><strong>' + reason_icon + ' ' + reason_category + '</strong> <small class="text-muted">(' + reason_id + ')</small></div>')}

            {'<div class="alert alert-secondary border-0 mt-0"><em>' + detail_problem + '</em></div>' if detail_problem and detail_problem != reason_detail_text else ''}

            <div class="row g-3">
              <!-- Info principal -->
              <div class="col-md-6">
                <div class="card bg-dark text-light border-info h-100">
                  <div class="card-header">📄 Datos del reclamo</div>
                  <div class="card-body">
                    <div><strong>Motivo:</strong> {reason_icon} {reason_label} <small class="text-muted">({reason_id})</small></div>
                    {'<div class="mt-1"><strong>Nombre interno:</strong> <code>' + reason_name + '</code></div>' if reason_name else ''}
                    <div class="mt-1"><strong>Recurso:</strong> {resource_link}</div>
                    <div class="mt-1"><strong>Entregado:</strong> {'✅ Sí' if fulfilled else '❌ No' if fulfilled is not None else '—'}</div>
                    <div class="mt-1"><strong>Cantidad reclamada:</strong> {claimed_qty} ({quantity_type})</div>
                    <div class="mt-1"><strong>Versión claim:</strong> {claim.get('claim_version', '—')}</div>
                    {'<hr><h6 class="mt-2">🏷️ Clasificación RMA</h6><div><strong>Triage:</strong> ' + ', '.join(f'<span class="badge bg-secondary">{t}</span>' for t in triage_tags) + '</div>' if triage_tags else ''}
                    {'<div class="mt-1"><strong>Resoluciones esperadas:</strong> ' + ', '.join(f'<span class="badge bg-outline-info border border-info">{r}</span>' for r in expected_resolutions) + '</div>' if expected_resolutions else ''}
                    <hr>
                    <div><strong>Creado:</strong> {claim.get('date_created', '—')}</div>
                    <div><strong>Última actualización:</strong> {claim.get('last_updated', '—')}</div>
                  </div>
                </div>
              </div>

              <!-- Responsable y acciones -->
              <div class="col-md-6">
                <div class="card bg-dark text-light border-warning h-100">
                  <div class="card-header">⚡ Acciones pendientes</div>
                  <div class="card-body">
                    {'<div class="mb-2"><strong>Responsable actual:</strong> ' + responsible_str + '</div>' if action_responsible else ''}
                    {'<div class="mb-2"><strong>Estado:</strong> ' + detail_title + '</div>' if detail_title else ''}
                    {'<div class="mb-2"><em>' + detail_desc + '</em></div>' if detail_desc else ''}
                    {('<div class="mb-3"><strong>Fecha límite:</strong> <span class="text-warning">' + detail_due + '</span></div>') if detail_due else ''}
                    <hr>
                    <h6>Acciones del vendedor:</h6>
                    {actions_html}
                  </div>
                </div>
              </div>
            </div>

            <!-- Players -->
            <div class="row g-3 mt-1">
              <div class="col-md-6">
                <div class="card bg-dark text-light border-secondary">
                  <div class="card-body py-2">
                    <strong>🛒 Reclamante:</strong> {complainant.get('type', '—')} — User ID: <code>{complainant.get('user_id', '—')}</code>
                  </div>
                </div>
              </div>
              <div class="col-md-6">
                <div class="card bg-dark text-light border-secondary">
                  <div class="card-body py-2">
                    <strong>🏪 Respondente:</strong> {respondent.get('type', '—')} — User ID: <code>{respondent.get('user_id', '—')}</code>
                  </div>
                </div>
              </div>
            </div>

            {resolution_html}
            """)

        except Exception as e:
            html_parts.append(f"<div class='alert alert-danger'>❌ Error al cargar claim {claim_id}: {e}</div>")

        # Agregar JSON crudo debajo
        html_parts.append("<h5 class='mt-4'>📦 JSON crudo del claim</h5>")
        html_parts.append(render_json_as_html(data))
        return "".join(html_parts)

    elif resource.startswith("/seller-promotions/"):
        token = get_token()
        url = f"https://api.mercadolibre.com{resource}?app_version=v2"
        res = ml_api_get(url, headers={"Authorization": f"Bearer {token}"})

        if res.status_code != 200:
            html_parts.append(
                f"<div class='alert alert-danger'>❌ Error {res.status_code} consultando {resource}: {res.text}</div>"
            )
            return "".join(html_parts)

        offer_data = res.json()

        # 1) Mostrar el JSON de la offer
        html_parts.append(render_json_as_html(offer_data))

        # 2) Si la offer trae item_id, renderizar ABAJO la vista de /items/{id}/price_to_win
        item_id = offer_data.get("item_id")
        if item_id:
            try:
                ptw_res = ml_api_get(
                    f"https://api.mercadolibre.com/items/{item_id}/price_to_win?version=v2",
                    headers={"Authorization": f"Bearer {token}"}
                )
                if ptw_res.status_code == 200:
                    ptw_data = ptw_res.json()
                    html_parts.append("<h4 class='mt-4'>🏁 Catálogo</h4>")
                    # 👉 reusar la misma lógica de tu función, renderizando price_to_win dentro de offer
                    html_parts.append(render_ml_view(f"/items/{item_id}/price_to_win?version=v2", ptw_data))
                else:
                    html_parts.append(
                        f"<div class='alert alert-warning'>⚠️ No se pudo cargar price_to_win de {item_id}: {ptw_res.text}</div>"
                    )
            except Exception as e:
                html_parts.append(
                    f"<div class='alert alert-warning'>⚠️ Error al cargar price_to_win de {item_id}: {e}</div>"
                )

        # Importante: cortamos acá para no ejecutar el bloque genérico final
        return "".join(html_parts)

    # -------------------------------
    # Siempre: tabla JSON
    # -------------------------------
    html_parts.append(render_json_as_html(data))
    return "".join(html_parts)


def make_item_card(item_id, ml_url, ml_data=None):
    """Helper para renderizar una card de un item MLA"""
    try:
        if not ml_data:
            token = get_token()
            res = ml_api_get(
                f"https://api.mercadolibre.com/items/{item_id}",
                headers={"Authorization": f"Bearer {token}"}
            )
            ml_data = res.json()
    except Exception:
        ml_data = {}

    title = ml_data.get("title", f"Item {item_id}")
    price = ml_data.get("price", "—")
    currency = ml_data.get("currency_id", "")
    thumbnail = ml_data.get("thumbnail", "")

    return f"""
        <h3>Producto:</h3>
        <a href="{ml_url}" target="_blank" rel="noopener noreferrer" class="text-decoration-none text-reset">
          <div class="card mb-3 bg-dark text-light border-secondary" style="max-width: 540px;">
            <div class="row g-0">
              <div class="col-md-4 d-flex align-items-center justify-content-center p-2">
                <img src="{thumbnail}" alt="{title}" class="img-fluid rounded-start" style="max-height: 100px; object-fit: cover;" />
              </div>
              <div class="col-md-8">
                <div class="card-body">
                  <h5 class="card-title">{title}</h5>
                  <p class="card-text">{currency} {price}</p>
                  <p class="card-text"><small class="text-muted">Click para ver en Mercado Libre</small></p>
                </div>
              </div>
            </div>
          </div>
        </a>
    """

@app.route("/auth")
def auth():
    # El state va firmado con HMAC y lo verifica /callback. Sin esto, cualquiera
    # puede mandar su propio ?code= y dejar la app operando contra su cuenta.
    state = generate_oauth_state()
    auth_url = (
        f"https://auth.mercadolibre.com.ar/authorization?"
        f"response_type=code&client_id={ML_CLIENT_ID}&redirect_uri={ML_REDIRECT_URI}"
        f"&state={state}"
    )
    return redirect(auth_url)

@app.route("/callback")
def callback():
    # Se valida el state ANTES de canjear el code. Un code inyectado por un
    # tercero sobrescribia ml_tokens fila id=1 y dejaba la app entera trabajando
    # contra la cuenta del atacante.
    state_ok, state_err = verify_oauth_state(request.args.get("state"))
    if not state_ok:
        print(f"⛔ CALLBACK STATE RECHAZADO motivo={state_err}")
        return "Parámetro 'state' inválido o vencido", 400

    code = request.args.get("code")
    if not code:
        return "Falta el parámetro 'code'", 400

    token_url = "https://api.mercadolibre.com/oauth/token"
    payload = {
        "grant_type": "authorization_code",
        "client_id": ML_CLIENT_ID,
        "client_secret": ML_CLIENT_SECRET,
        "code": code,
        "redirect_uri": ML_REDIRECT_URI,
    }

    response = requests.post(token_url, data=payload, timeout=ML_HTTP_TIMEOUT)
    token_data = response.json()
    # Antes se logueaba token_data entero: el access_token y el refresh_token
    # completos quedaban en texto plano en los logs en cada refresh. Solo campos
    # no sensibles.
    print(
        "🔑 Token recibido:",
        {
            "expires_in": token_data.get("expires_in"),
            "user_id": token_data.get("user_id"),
        },
    )

    if "access_token" in token_data:
        save_token_to_db(token_data)
        # opcional: actualizar cache local
        global ACCESS_TOKEN, EXPIRATION
        ACCESS_TOKEN = token_data["access_token"]
        EXPIRATION = time.time() + int(token_data.get("expires_in", 0)) - 60
        return "Token obtenido y guardado ✅", 200

    return jsonify(token_data), 400

@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        evento = request.get_json(silent=True, force=True)
        if not evento:
            return "JSON inválido o vacío", 400

        resource = evento.get("resource") or ""
        results = {
            "received_resource": resource,
            "insert_original": None,
            "preview_refreshed": False,
            "errors": [],
        }
        inserted_count = 0

        # Insert + snapshot en una sola conexión (evita presión sobre el pool)
        try:
            with db_cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO webhooks (topic, user_id, resource, payload, webhook_id)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (webhook_id) DO NOTHING
                    """,
                    (
                        evento.get("topic"),
                        evento.get("user_id"),
                        resource,
                        Json(evento),
                        evento.get("_id"),
                    ),
                )
                results["insert_original"] = {
                    "rowcount": cur.rowcount,
                    "webhook_id": evento.get("_id"),
                }
                inserted_count = cur.rowcount

                if inserted_count > 0:
                    with _topics_cache_lock:
                        _topics_cache["value"] = None
                        _topics_cache["expires_at"] = 0.0

                    # Same transaction as the notice: stored both or none. worker_notices finishes it.
                    topic = evento.get("topic")
                    if topic in ACTIVITY_TOPICS:
                        needs_ml = topic != "orders_v2" or _id_final(resource) is None
                        cur.execute(
                            """
                            INSERT INTO ml_notice_queue (webhook_id, topic, resource, sent, needs_ml)
                            VALUES (%s, %s, %s, %s, %s) ON CONFLICT (webhook_id) DO NOTHING
                            """,
                            (evento.get("_id"), topic, resource, evento.get("sent"), needs_ml),
                        )

                # Snapshot latest por (topic, resource), best-effort
                if inserted_count > 0 and resource:
                    try:
                        cur.execute("SAVEPOINT latest")
                        cur.execute(
                            """
                            INSERT INTO webhook_latest (topic, resource, webhook_id, received_at, payload)
                            VALUES (%s, %s, %s, NOW(), %s)
                            ON CONFLICT (topic, resource) DO UPDATE SET
                                webhook_id = EXCLUDED.webhook_id,
                                received_at = EXCLUDED.received_at,
                                payload = EXCLUDED.payload
                            """,
                            (
                                evento.get("topic"),
                                resource,
                                evento.get("_id"),
                                Json(evento),
                            ),
                        )
                    except Exception as e:
                        # Without the savepoint, this failure would undo the notice itself in silence.
                        cur.execute("ROLLBACK TO SAVEPOINT latest")
                        results["errors"].append(f"upsert_webhook_latest: {e}")
        except Exception as e:
            print(f"❌ Aviso de ML sin guardar, ML lo reintenta: {e}")
            return "Aviso no guardado", 503

        # A notice ML sends again was already stored and queued: nothing else to do.
        if inserted_count == 0:
            return ("Evento repetido", 200) if not DEBUG_WEBHOOK else (jsonify(results), 200)

        # Refrescar preview del MISMO resource (no rompe el webhook si falla)
        try:
            if resource.startswith("/seller-promotions/"):
                _process_promotion_webhook(resource)
            elif resource:
                if WEBHOOK_PREVIEW_ASYNC:
                    enqueued, enqueue_err = _enqueue_preview_job(resource)
                    if not enqueued:
                        _run_preview_in_background(resource)
                        if enqueue_err:
                            results["errors"].append(f"enqueue_preview_job: {enqueue_err}")
                else:
                    fetch_and_store_preview(resource)
                results["preview_refreshed"] = True
        except Exception as e:
            results["errors"].append(f"fetch_and_store_preview: {e}")

        if DEBUG_WEBHOOK:
            return jsonify(results), 200
        return "Evento recibido", 200

    except Exception as e:
        # último recurso
        if DEBUG_WEBHOOK:
            return jsonify({"ok": False, "fatal": str(e)}), 500
        return "Error interno", 500


@app.route("/api/webhooks", methods=["GET"])
def get_webhooks():
    try:
        topic = request.args.get("topic")
        if not topic:
            return jsonify({"error": "Falta parámetro 'topic'"}), 400

        limit = _clamp_limit(request.args.get("limit"))
        raw_offset = request.args.get("offset", "0")
        try:
            offset = max(0, int(raw_offset))
        except (TypeError, ValueError):
            return jsonify({"error": "Parámetro 'offset' inválido"}), 400

        cursor_raw = request.args.get("cursor")
        cursor_pair = None
        if cursor_raw:
            try:
                cursor_pair = _decode_webhooks_cursor(cursor_raw)
            except Exception:
                return jsonify({"error": "Parámetro 'cursor' inválido"}), 400

        use_cursor_mode = WEBHOOKS_CURSOR_MODE or bool(cursor_pair)

        # Una sola conexión para count + query principal (evita pool exhaustion).
        # Detectamos snapshot table dentro del mismo bloque; si falla, fallback legado.
        with db_cursor() as cur:
            snapshot_available = True
            try:
                cur.execute("SELECT COUNT(*) FROM webhook_latest WHERE topic = %s", (topic,))
                total = cur.fetchone()[0]
            except Exception:
                snapshot_available = False

            if not snapshot_available:
                # Rollback implícito por el error anterior; reconectar en el mismo cursor.
                cur.connection.rollback()
                cur.execute("""
                    WITH latest AS (
                        SELECT resource, MAX(received_at) AS max_received
                        FROM webhooks
                        WHERE topic = %s
                        GROUP BY resource
                    )
                    SELECT COUNT(*) FROM latest
                """, (topic,))
                total = cur.fetchone()[0]

            if snapshot_available:
                if use_cursor_mode:
                    if cursor_pair:
                        cur.execute("""
                            SELECT
                                wl.payload,
                                p.title, p.price, p.currency_id, p.thumbnail, p.winner, p.winner_price, p.status, wl.received_at, p.brand, p.extra_data,
                                wl.resource
                            FROM webhook_latest wl
                            LEFT JOIN ml_previews p ON p.resource = wl.resource
                            WHERE wl.topic = %s
                              AND (wl.received_at, wl.resource) < (%s, %s)
                            ORDER BY wl.received_at DESC, wl.resource DESC
                            LIMIT %s
                        """, (topic, cursor_pair[0], cursor_pair[1], limit))
                    else:
                        cur.execute("""
                            SELECT
                                wl.payload,
                                p.title, p.price, p.currency_id, p.thumbnail, p.winner, p.winner_price, p.status, wl.received_at, p.brand, p.extra_data,
                                wl.resource
                            FROM webhook_latest wl
                            LEFT JOIN ml_previews p ON p.resource = wl.resource
                            WHERE wl.topic = %s
                            ORDER BY wl.received_at DESC, wl.resource DESC
                            LIMIT %s
                        """, (topic, limit))
                else:
                    cur.execute("""
                        SELECT
                            wl.payload,
                            p.title, p.price, p.currency_id, p.thumbnail, p.winner, p.winner_price, p.status, wl.received_at, p.brand, p.extra_data,
                            wl.resource
                        FROM webhook_latest wl
                        LEFT JOIN ml_previews p ON p.resource = wl.resource
                        WHERE wl.topic = %s
                        ORDER BY wl.received_at DESC, wl.resource DESC
                        LIMIT %s OFFSET %s
                    """, (topic, limit, offset))
            else:
                if use_cursor_mode:
                    if cursor_pair:
                        cur.execute("""
                            WITH latest AS (
                                SELECT resource, MAX(received_at) AS max_received
                                FROM webhooks
                                WHERE topic = %s
                                GROUP BY resource
                            )
                            SELECT
                                w.payload,
                                p.title, p.price, p.currency_id, p.thumbnail, p.winner, p.winner_price, p.status, w.received_at, p.brand, p.extra_data,
                                w.resource
                            FROM latest
                            JOIN webhooks w
                              ON w.resource = latest.resource
                             AND w.received_at = latest.max_received
                            LEFT JOIN ml_previews p ON p.resource = w.resource
                            WHERE (w.received_at, w.resource) < (%s, %s)
                            ORDER BY w.received_at DESC, w.resource DESC
                            LIMIT %s
                        """, (topic, cursor_pair[0], cursor_pair[1], limit))
                    else:
                        cur.execute("""
                            WITH latest AS (
                                SELECT resource, MAX(received_at) AS max_received
                                FROM webhooks
                                WHERE topic = %s
                                GROUP BY resource
                            )
                            SELECT
                                w.payload,
                                p.title, p.price, p.currency_id, p.thumbnail, p.winner, p.winner_price, p.status, w.received_at, p.brand, p.extra_data,
                                w.resource
                            FROM latest
                            JOIN webhooks w
                              ON w.resource = latest.resource
                             AND w.received_at = latest.max_received
                            LEFT JOIN ml_previews p ON p.resource = w.resource
                            ORDER BY w.received_at DESC, w.resource DESC
                            LIMIT %s
                        """, (topic, limit))
                else:
                    cur.execute("""
                        WITH latest AS (
                            SELECT resource, MAX(received_at) AS max_received
                            FROM webhooks
                            WHERE topic = %s
                            GROUP BY resource
                        )
                        SELECT
                            w.payload,
                            p.title, p.price, p.currency_id, p.thumbnail, p.winner, p.winner_price, p.status, w.received_at, p.brand, p.extra_data,
                            w.resource
                        FROM latest
                        JOIN webhooks w
                          ON w.resource = latest.resource
                         AND w.received_at = latest.max_received
                        LEFT JOIN ml_previews p ON p.resource = w.resource
                        ORDER BY w.received_at DESC, w.resource DESC
                        LIMIT %s OFFSET %s
                    """, (topic, limit, offset))

            rows_db = cur.fetchall()

        # 3) Construcción de respuesta (ya fuera del with: el cursor está cerrado)
        rows = []
        for row in rows_db:
            payload = row[0]
            # payload puede venir como jsonb (dict) o como string
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    payload = {"raw": payload}

            preview = {
                "title": row[1],
                "price": row[2],
                "currency_id": row[3],
                "thumbnail": row[4],
                "winner": row[5],
                "winner_price": row[6],
                "status": row[7],
                "brand": row[9],
                "extra_data": row[10] or {},
            }

            # Adjuntamos preview siempre (si no hay, vendrá con None en sus campos)
            payload["db_preview"] = preview
            local_dt = row[8].astimezone(ZoneInfo("America/Argentina/Buenos_Aires"))
            payload["received_at"] = local_dt.strftime("%Y-%m-%d %H:%M:%S")
            rows.append(payload)

        next_cursor = None
        if use_cursor_mode and rows_db:
            last_received_at = rows_db[-1][8]
            last_resource = rows_db[-1][11]
            next_cursor = _encode_webhooks_cursor(last_received_at, last_resource)

        return jsonify({
            "topic": topic,
            "events": rows,
            "pagination": {
                "limit": limit,
                "offset": offset,
                "total": total,
                "mode": "cursor" if use_cursor_mode else "offset",
                "next_cursor": next_cursor,
            }
        })

    except Exception as e:
        import traceback
        print("❌ Error leyendo DB:", e)
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500





@app.route("/api/ml/render")
def render_meli_resource():
    resource = request.args.get("resource")
    if not resource:
        return "Falta el parámetro 'resource'", 400

    try:
        token = get_token()

        if "/price_to_win" in resource:
            resource += ("&" if "?" in resource else "?") + "version=v2"

        # La validacion va DESPUES de agregar version=v2: si fuera antes, el
        # append seria una via para inyectar sobre un resource ya aprobado.
        ml_url, motivo = build_ml_api_url(resource)
        if ml_url is None:
            # Loguear el resource recibido: es la evidencia del intento.
            print(f"⛔ RENDER RESOURCE RECHAZADO motivo={motivo} resource={resource!r}")
            return "Parámetro 'resource' inválido", 400

        # MODO OBSERVACION — no bloquea todavia.
        # Aparte de la exfiltracion del token, esta ruta es un proxy de lectura
        # arbitraria hacia la API de ML: encadenando /api/webhooks con esta se
        # llega a ordenes, envios y datos personales de compradores. Bloquear de
        # una podria romper consumidores que todavia no tenemos inventariados
        # (Fase 1 del plan). Por ahora solo se registra.
        # ACTIVAR EL BLOQUEO cuando este log deje de mostrar recursos legitimos:
        # cambiar este print por un return 403.
        if not ml_resource_in_allowlist(resource):
            print(f"⚠️ RENDER FUERA DE ALLOWLIST resource={resource!r}")

        res = ml_api_get(
            ml_url,
            headers={"Authorization": f"Bearer {token}"}
        )

        # Si la respuesta de ML no es JSON (ej: ZPL texto plano, ZIP binario), devolver crudo
        ml_content_type = res.headers.get("content-type", "")
        if "application/json" not in ml_content_type:
            return res.content, res.status_code, {"Content-Type": ml_content_type}

        data = res.json()

        # Si piden JSON plano, devolver sin renderizar
        if request.args.get("format") == "json":
            return jsonify(data)

        body = render_ml_view(resource, data)

        final_html = f"""
        <html>
          <head>
            <meta charset="utf-8">
            <title>Consultas ML API</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
            <link rel="apple-touch-icon" href={FAVICON_DIR}>
          </head>
          <body class="bg-dark text-light p-3" data-bs-theme="dark">
            {body}
          </body>
        </html>
        """
        return final_html, 200
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("❌ Error en renderizado:", e)
        return f"Error interno en renderizado: {e}", 500

@app.route("/api/webhooks/topics", methods=["GET"])
def get_topics():
    try:
        now = time.time()
        if WEBHOOK_TOPICS_CACHE_TTL > 0:
            with _topics_cache_lock:
                if _topics_cache["value"] is not None and now < _topics_cache["expires_at"]:
                    return jsonify(_topics_cache["value"])

        with db_cursor() as cur:
            cur.execute("""
                SELECT topic, COUNT(*)
                FROM webhooks
                GROUP BY topic
                ORDER BY COUNT(*) DESC
            """)
            topics = [{"topic": row[0], "count": row[1]} for row in cur.fetchall()]

        if WEBHOOK_TOPICS_CACHE_TTL > 0:
            with _topics_cache_lock:
                _topics_cache["value"] = topics
                _topics_cache["expires_at"] = time.time() + WEBHOOK_TOPICS_CACHE_TTL

        return jsonify(topics)
    except Exception as e:
        print("❌ Error obteniendo topics:", e)
        return jsonify({"error": str(e)}), 500




@app.route("/api/ml/orders", methods=["GET"])
def ml_orders_read():
    """Lectura acotada de ordenes y envios para consumidores de ingesta.

    Contrato: responde JSON SIEMPRE, incluso cuando ML contesta HTML o cuando
    falla la red. El consumidor parsea una sola forma de respuesta.

    El status de ML se preserva tal cual (404 de orden inexistente sigue siendo
    404) para que el consumidor distinga "no existe" de "fallo la lectura".
    """
    resource = request.args.get("resource")
    if not resource:
        return jsonify({"error": "Falta parametro resource"}), 400

    # Primero el patron: lo que no es de la ingesta no llega ni a construir URL.
    if not ml_orders_resource_permitido(resource):
        # El resource crudo va al log, no a la respuesta: reflejarlo seria un
        # XSS si el consumidor lo pinta, y le confirma el payload al atacante.
        print(f"\u26d4 ORDERS RESOURCE RECHAZADO resource={resource!r}")
        return jsonify({
            "error": "resource no permitido; se aceptan /orders/search, /orders/<id>, /orders/<id>/discounts, /shipments/<id>, /shipments/<id>/costs, /shipments/<id>/items y /packs/<id>"
        }), 400

    # Y despues la validacion de host sobre la URL ya construida, que es la que
    # protege el token del vendedor. El patron no la reemplaza.
    ml_url, motivo = build_ml_api_url(resource)
    if ml_url is None:
        print(f"\u26d4 ORDERS RESOURCE INVALIDO motivo={motivo} resource={resource!r}")
        return jsonify({"error": "resource invalido"}), 400

    try:
        res = ml_api_get(ml_url, headers={"Authorization": f"Bearer {get_token()}"})
    except Exception as e:
        print(f"\u274c Error leyendo {resource!r} de ML:", e)
        return jsonify({"error": "no se pudo leer el recurso de ML"}), 502

    try:
        return jsonify(sin_comprador(resource, res.json())), res.status_code
    except Exception:
        # ML contesto algo que no es JSON (HTML de error, body vacio). El cuerpo
        # crudo no se propaga: el consumidor espera JSON.
        print(f"\u26a0\ufe0f Respuesta no-JSON de ML status={res.status_code} resource={resource!r}")
        return jsonify({
            "error": "respuesta no-JSON de ML",
            "ml_status": res.status_code,
        }), res.status_code if res.status_code >= 400 else 502



@app.route("/api/ml/billing", methods=["GET"])
def ml_billing_read():
    """Lectura de facturacion para conciliar lo que ML liquida.

    Mismo contrato de respuesta que /api/ml/orders: JSON siempre, status de ML
    preservado, el resource crudo va al log y no al body.

    Suma un 429 propio. El rate limit de facturacion (5/min) es de la CUENTA:
    un consumidor que consulte por orden lo agota y deja sin facturacion a todo
    lo demas que corre en esta app. Frenarlo aca cuesta un 429 reintentable;
    dejarlo pasar cuesta el limite de la cuenta entera.
    """
    global _billing_last_call

    resource = request.args.get("resource")
    if not resource:
        return jsonify({"error": "Falta parametro resource"}), 400

    if not ml_billing_resource_permitido(resource):
        print(f"\u26d4 BILLING RESOURCE RECHAZADO resource={resource!r}")
        return jsonify({
            "error": "resource no permitido; se aceptan los periodos y el detalle de facturacion"
        }), 400

    ml_url, motivo = build_ml_api_url(resource)
    if ml_url is None:
        print(f"\u26d4 BILLING RESOURCE INVALIDO motivo={motivo} resource={resource!r}")
        return jsonify({"error": "resource invalido"}), 400

    # El throttle rechaza en vez de esperar: hacer dormir al request solo mueve
    # el problema al worker, y el consumidor ya sabe reintentar un 429.
    with _billing_lock:
        restante = BILLING_MIN_INTERVAL_SECONDS - (time.time() - _billing_last_call)
        if restante > 0:
            return jsonify({
                "error": "facturacion throttleada; el limite de ML es por cuenta",
                "retry_after": int(restante) + 1,
            }), 429, {"Retry-After": str(int(restante) + 1)}
        _billing_last_call = time.time()

    try:
        res = ml_api_get(ml_url, headers={"Authorization": f"Bearer {get_token()}"})
    except Exception as e:
        print(f"\u274c Error leyendo {resource!r} de facturacion:", e)
        return jsonify({"error": "no se pudo leer facturacion de ML"}), 502

    try:
        return jsonify(res.json()), res.status_code
    except Exception:
        print(f"\u26a0\ufe0f Respuesta no-JSON de facturacion status={res.status_code}")
        return jsonify({
            "error": "respuesta no-JSON de ML",
            "ml_status": res.status_code,
        }), res.status_code if res.status_code >= 400 else 502



@app.route("/api/ml/inventory", methods=["GET"])
def ml_inventory_read():
    """Lectura de stock y reposicion de Full para meli-full-report.

    Mismo contrato de respuesta que /api/ml/orders: JSON siempre, status de ML
    preservado, el resource crudo va al log y no al body.

    El 206 se preserva y se reenvia x-content-missing: ML contesta 206 cuando le
    falta una parte del dato (por ejemplo un deposito del stock), y ese header
    dice cual. Pasarlo como 200 haria que el consumidor tome un stock parcial
    por completo.

    El cuerpo va sin tocar: a diferencia de packs y costs, ninguno de estos
    recursos trae datos del comprador, asi que sin_comprador no aplica.
    """
    resource = request.args.get("resource")
    if not resource:
        return jsonify({"error": "Falta parametro resource"}), 400

    if not ml_inventory_resource_permitido(resource):
        print(f"\u26d4 INVENTORY RESOURCE RECHAZADO resource={resource!r}")
        return jsonify({
            "error": "resource no permitido; se aceptan /items/bulk?ids=<hasta 20 MLA> (y /items?ids=, deprecado, reenviado como bulk), /user-products/<MLAU>/stock y /marketplace/fbm/user-products/<MLAU>/replenishment?country=AR"
        }), 400

    ml_url, motivo = build_ml_api_url(ml_inventory_upstream_resource(resource))
    if ml_url is None:
        print(f"\u26d4 INVENTORY RESOURCE INVALIDO motivo={motivo} resource={resource!r}")
        return jsonify({"error": "resource invalido"}), 400

    # Los headers de caller los pone la app, nunca el consumidor: el seller es
    # el dueno del token, y dejar elegirlo seria dejar leer como otro. Solo
    # reposicion los lleva, asi que solo ahi se lee el seller_id; un fallo de
    # esa lectura no tiene por que tirar el stock.
    caller = {}
    if ML_INVENTORY_REPLENISHMENT_PATTERN.fullmatch(resource):
        try:
            seller_id = _promos_seller_id()
        except Exception as e:
            print("❌ Error leyendo seller_id para reposicion:", e)
            seller_id = None
        if seller_id is None:
            return jsonify({"error": "seller_id no disponible (ml_tokens.user_id fila id=1)"}), 500
        caller = {"x-caller-id": str(seller_id), "x-caller-siteId": "MLA"}

    try:
        res = ml_api_get(ml_url, headers={"Authorization": f"Bearer {get_token()}", **caller})
    except Exception as e:
        print(f"\u274c Error leyendo {resource!r} de inventario:", e)
        return jsonify({"error": "no se pudo leer el recurso de ML"}), 502

    try:
        cuerpo = res.json()
    except Exception:
        print(f"\u26a0\ufe0f Respuesta no-JSON de inventario status={res.status_code} resource={resource!r}")
        return jsonify({
            "error": "respuesta no-JSON de ML",
            "ml_status": res.status_code,
        }), res.status_code if res.status_code >= 400 else 502

    extra = {}
    faltante = res.headers.get("x-content-missing")
    if faltante:
        extra["x-content-missing"] = faltante
    return jsonify(cuerpo), res.status_code, extra



@app.route("/api/ml/payment", methods=["GET"])
def ml_payment_read():
    """Neto liquidado y retenciones de un pago, proyectado.

    Toma payment_id (no resource): el consumidor no elige la ruta, solo el pago.
    Es una superficie mas chica que un allowlist de recursos, y aca alcanza.
    """
    payment_id = request.args.get("payment_id")
    if not payment_id:
        return jsonify({"error": "Falta parametro payment_id"}), 400

    mp_url, motivo = build_mp_payment_url(payment_id)
    if mp_url is None:
        print(f"\u26d4 PAYMENT ID RECHAZADO motivo={motivo} payment_id={payment_id!r}")
        return jsonify({"error": "payment_id invalido"}), 400

    try:
        res = ml_api_get(mp_url, headers={"Authorization": f"Bearer {get_token()}"})
    except Exception as e:
        print(f"\u274c Error leyendo el pago {payment_id!r} de Mercado Pago:", e)
        return jsonify({"error": "no se pudo leer el pago"}), 502

    try:
        cuerpo = res.json()
    except Exception:
        print(f"\u26a0\ufe0f Respuesta no-JSON de Mercado Pago status={res.status_code}")
        return jsonify({"error": "respuesta no-JSON de Mercado Pago",
                        "mp_status": res.status_code}), 502

    if res.status_code >= 400:
        # El cuerpo del error de MP no se propaga: puede traer eco del request.
        print(f"\u26a0\ufe0f Pago {payment_id!r} status={res.status_code}")
        return jsonify({"error": "Mercado Pago rechazo la lectura del pago",
                        "mp_status": res.status_code}), res.status_code

    return jsonify(proyectar_pago(cuerpo)), 200



@app.route("/api/ml/claims", methods=["GET"])
def ml_claims_read():
    """Reclamos y devoluciones, proyectados. Acepta la busqueda y el detalle."""
    resource = request.args.get("resource")
    if not resource:
        return jsonify({"error": "Falta parametro resource"}), 400

    if not ml_claims_resource_permitido(resource):
        print(f"\u26d4 CLAIMS RESOURCE RECHAZADO resource={resource!r}")
        return jsonify({
            "error": "resource no permitido; se aceptan /post-purchase/v1/claims/search y /post-purchase/v1/claims/<id>"
        }), 400

    ml_url, motivo = build_ml_api_url(resource)
    if ml_url is None:
        print(f"\u26d4 CLAIMS RESOURCE INVALIDO motivo={motivo} resource={resource!r}")
        return jsonify({"error": "resource invalido"}), 400

    try:
        res = ml_api_get(ml_url, headers={"Authorization": f"Bearer {get_token()}"})
    except Exception as e:
        print(f"\u274c Error leyendo {resource!r} de reclamos:", e)
        return jsonify({"error": "no se pudo leer el reclamo"}), 502

    try:
        cuerpo = res.json()
    except Exception:
        print(f"\u26a0\ufe0f Respuesta no-JSON de reclamos status={res.status_code}")
        return jsonify({"error": "respuesta no-JSON de ML",
                        "ml_status": res.status_code}), 502

    if res.status_code >= 400:
        print(f"\u26a0\ufe0f Reclamo {resource!r} status={res.status_code}")
        return jsonify({"error": "ML rechazo la lectura del reclamo",
                        "ml_status": res.status_code}), res.status_code

    # La busqueda devuelve {data, paging}; el detalle, el reclamo solo.
    if isinstance(cuerpo, dict) and isinstance(cuerpo.get("data"), list):
        return jsonify({
            "data": [proyectar_reclamo(r) for r in cuerpo["data"]],
            "paging": cuerpo.get("paging"),
        }), 200

    return jsonify(proyectar_reclamo(cuerpo)), 200




def backfill_vinculos_actividad(aplicar=False, limite=None, topics=None, progreso=None):
    """Completa el order_id/pack_id de los eventos que quedaron sin vinculo.

    Es un UPDATE EN SU LUGAR: mismo id, mismo occurred_at, mismo orden. No
    inserta ni borra nada. Eso importa porque los consumidores guardan el cursor
    entre corridas: reinsertar un evento por delante del cursor de alguien se lo
    haria perder, y reordenar el feed le haria re-drenar de mas.

    Lee, CIERRA la conexion, resuelve contra ML y recien despues escribe.
    Resolver mil eventos son minutos de HTTP, y hacerlos con el cursor abierto le
    saca una conexion al pool todo ese rato.

    No escribe salvo que se lo pidan: un backfill que corre solo por invocarlo es
    una trampa. Una fila que sigue sin resolver no se toca, porque escribir NULL
    sobre NULL solo gasta una escritura.

    topics acota el barrido. Sirve porque no todo pendiente es un error: los
    pagos de tipo bonificacion no tienen orden y nunca la van a tener, asi que
    incluirlos es gastar una llamada por cada uno para nada.
    """
    if topics:
        desconocidos = [t for t in topics if t not in ACTIVITY_TOPICS]
        if desconocidos:
            raise ValueError(f"topics fuera del puente: {desconocidos}")
    buscados = list(topics) if topics else list(ACTIVITY_TOPICS)

    with db_cursor() as cur:
        cur.execute(
            """
            SELECT id, topic, resource
            FROM ml_activity
            WHERE order_id IS NULL AND pack_id IS NULL AND topic = ANY(%s)
            ORDER BY id ASC
            LIMIT %s
            """,
            (buscados, limite if limite else 100000),
        )
        pendientes = cur.fetchall()

    resumen = {"pendientes": len(pendientes), "revisados": 0, "resueltos": 0,
               "sin_resolver": 0, "aplicado": bool(aplicar)}
    hallazgos = []

    # Fuera de la conexion: aca vive el tiempo de esta funcion.
    for _id, topic, resource in pendientes:
        order_id, pack_id = resolver_vinculo_actividad(topic, resource)
        resumen["revisados"] += 1
        if order_id is None and pack_id is None:
            resumen["sin_resolver"] += 1
        else:
            resumen["resueltos"] += 1
            hallazgos.append((order_id, pack_id, _id))
        if progreso:
            progreso(dict(resumen))

    if aplicar and hallazgos:
        with db_cursor() as cur:
            for order_id, pack_id, _id in hallazgos:
                cur.execute(
                    "UPDATE ml_activity SET order_id = %s, pack_id = %s WHERE id = %s",
                    (order_id, pack_id, _id),
                )

    return resumen


def _encode_activity_cursor(ultimo_id):
    """Opaco a proposito: el consumidor lo guarda y lo devuelve, no lo lee. Si
    manana el almacenamiento cambia, el cursor cambia de contenido y nadie se
    entera."""
    return base64.urlsafe_b64encode(f"a1|{int(ultimo_id)}".encode("utf-8")).decode("ascii")


def _decode_activity_cursor(cursor):
    version, _, crudo = base64.urlsafe_b64decode(cursor.encode("utf-8")).decode("utf-8").partition("|")
    if version != "a1":
        raise ValueError("version de cursor desconocida")
    return int(crudo)


@app.route("/api/ml/activity", methods=["GET"])
def ml_activity_read():
    """Que ventas se movieron, desde el cursor del consumidor.

    Devuelve el HECHO y nada mas: topic, a que venta aplica, cuando lo emitio ML
    y cuando lo registramos. Sin texto de mensajes, sin direcciones, sin datos
    del comprador.
    """
    since = request.args.get("since")
    ultimo_id = 0
    if since:
        try:
            ultimo_id = _decode_activity_cursor(since)
        except Exception:
            # No se devuelve todo desde cero: el consumidor reprocesaria el
            # historico entero creyendo que son novedades.
            return jsonify({"error": "cursor invalido"}), 400

    topics = None
    crudo = request.args.get("topics")
    if crudo:
        topics = [t.strip() for t in crudo.split(",") if t.strip()]
        desconocidos = [t for t in topics if t not in ACTIVITY_TOPICS]
        if desconocidos:
            return jsonify({
                "error": "topic no disponible en el puente",
                "topics_disponibles": list(ACTIVITY_TOPICS),
            }), 400

    limit = _clamp_limit(request.args.get("limit"))

    condiciones = ["id > %s"]
    params = [ultimo_id]
    if topics:
        condiciones.append("topic = ANY(%s)")
        params.append(topics)

    consulta = f"""
        SELECT id, topic, resource, order_id, pack_id, sent, occurred_at
        FROM ml_activity
        WHERE {' AND '.join(condiciones)}
        ORDER BY id ASC
        LIMIT %s
    """
    params.append(limit)

    try:
        with db_cursor() as cur:
            cur.execute(consulta, tuple(params))
            filas = cur.fetchall()
    except Exception as e:
        print("\u274c Error leyendo actividad:", e)
        return jsonify({"error": "no se pudo leer la actividad"}), 500

    eventos = []
    for fila in filas:
        _id, topic, resource, order_id, pack_id, sent, occurred_at = fila
        eventos.append({
            "topic": topic,
            "order_id": order_id,
            "pack_id": pack_id,
            "resource": resource,
            # sent lo emite ML: es contra esto que el consumidor ordena y aplica
            # su guarda de secuencia. occurred_at es cuando lo registramos, y
            # sirve para auditar el retraso del puente, no para ordenar.
            "sent": sent,
            "occurred_at": occurred_at.isoformat() if hasattr(occurred_at, "isoformat") else occurred_at,
        })

    return jsonify({
        "events": eventos,
        "next_cursor": _encode_activity_cursor(filas[-1][0]) if filas else since,
        "has_more": len(filas) == limit,
    })



class _MlNotNow(Exception):
    pass


@app.route("/api/ml/activity/resolve", methods=["GET"])
def ml_activity_resolve():
    """For worker_notices: the order or pack of a notice, in a background turn. 503 when ML cannot answer now."""
    topic, resource = request.args.get("topic"), request.args.get("resource")
    if topic not in ACTIVITY_TOPICS or not resource:
        return jsonify({"error": "invalid topic or resource"}), 400
    try:
        get_token()  # the resolver would take a failed refresh for "it has no order"
    except Exception as error:
        print(f"⚠️ No se pudo resolver el vinculo de {topic}: {error}")
        return jsonify({"error": "no token now"}), 503
    try:
        order_id, pack_id = resolver_vinculo_actividad(topic, resource, get=_ml_get_or_not_now)
    except _MlNotNow:
        return jsonify({"error": "ML cannot answer now"}), 503
    return jsonify({"order_id": order_id, "pack_id": pack_id})


def _ml_get_or_not_now(url, headers=None):
    try:
        res = ml_api_get(url, headers=headers, max_retries=1)
    except requests.RequestException as error:
        raise _MlNotNow() from error
    if res.status_code == 429 or res.status_code == 401 or res.status_code >= 500:
        raise _MlNotNow()
    return res


@app.route("/api/ml/queue-status", methods=["GET"])
def ml_queue_status():
    """How far behind the notices are and how long the line to ML is."""
    with db_cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*), COUNT(*) FILTER (WHERE attempts > 1),
                   COALESCE(EXTRACT(EPOCH FROM NOW() - MIN(received_at)), 0)
            FROM ml_notice_queue
            """
        )
        pending, retrying, oldest = cur.fetchone()
    return jsonify({
        "notices": {"pending": pending, "retrying": retrying, "oldest_seconds": round(float(oldest))},
        "line": _ml_line.status(),
    })


@app.errorhandler(ClientGone)
def client_gone(_error):
    return "Client closed the request", 499


def _ping_guardado():
    """The last ping of worker_notices, that sends them from its own process."""
    try:
        with db_cursor() as cur:
            cur.execute("SELECT sent_at, topic, status, error FROM ml_activity_ping WHERE id = 1")
            row = cur.fetchone()
    except Exception as e:
        print(f"\u26a0\ufe0f No se pudo leer el ultimo ping: {e}")
        return None
    return {"cuando": row[0].isoformat(), "topic": row[1], "status": row[2], "error": row[3]} if row else None


@app.route("/api/ml/activity/ping-status", methods=["GET"])
def ml_activity_ping_status():
    """Si el ping esta configurado y como salio el ultimo.

    Existe porque el circuito del ping no se puede verificar desde ninguno de los
    dos extremos: el receptor no ve si salio, y aca no se ve si lo aceptaron
    salvo mirando logs en el servidor. El ping lo manda worker_notices y deja
    como salio en la base; aca se muestra.

    Nunca devuelve el token: del destino sale solo el host.
    """
    destino = None
    if ACTIVITY_PING_URL:
        try:
            destino = urlsplit(ACTIVITY_PING_URL).hostname
        except ValueError:
            destino = None

    return jsonify({
        "configurado": bool(ACTIVITY_PING_URL),
        "destino": destino,
        "token_presente": bool(ACTIVITY_PING_TOKEN),
        "topics": list(ACTIVITY_TOPICS),
        "ultimo": _ultimo_ping or _ping_guardado(),
        # Aviso de recompute de precios de promos (mismo destino y token).
        "recompute_precios": {
            "configurado": bool(_promo_recompute_url()),
            "ultimo": _ultimo_recompute,
        },
    })


@app.route("/api/ml/preview", methods=["GET", "POST"])
def ml_preview():
    resource = request.args.get("resource")
    if not resource:
        return jsonify({"error": "Falta parámetro resource"}), 400

    if not resource.startswith("/items/MLA"):
        return jsonify({"error": "Solo se soportan resources de items"}), 400

    return jsonify(fetch_and_store_preview(resource))

def _render_shipping_cost_section(mla_id, item_data, headers):
    """Fetch /users/{seller_id}/shipping_options/free (verbose) and render the
    FULL coverage values — the same query the persistence path uses to populate
    ml_seller_shipping_costs (what pricing reads). Best-effort, never raises.
    """
    try:
        # seller_id: prefer the item's own seller (matches the persistence
        # path); fall back to our own seller (ml_tokens.user_id, like /debug).
        seller_id = (item_data or {}).get("seller_id")
        if seller_id is None:
            with db_cursor() as cur:
                cur.execute("SELECT user_id FROM ml_tokens WHERE id = 1")
                row = cur.fetchone()
            seller_id = row[0] if row else None
        if seller_id is None:
            return "<div class='alert alert-warning'>⚠️ No se pudo resolver seller_id para el costo de envío.</div>"

        url = f"https://api.mercadolibre.com/users/{seller_id}/shipping_options/free"
        res = ml_api_get(url, headers=headers, params={"item_id": mla_id, "verbose": "true"})
        if res.status_code != 200:
            return f"<div class='alert alert-warning'>⚠️ shipping_options/free status={res.status_code} para {mla_id}.</div>"

        body = res.json()
        cov = ((body or {}).get("coverage") or {}).get("all_country") or {}
        list_cost = cov.get("list_cost")
        currency_id = cov.get("currency_id")
        billable_weight = cov.get("billable_weight")
        discount = cov.get("discount") or {}
        promoted_amount = discount.get("promoted_amount")
        rate = discount.get("rate")
        dtype = discount.get("type")

        raw_json = json.dumps(body, indent=2, ensure_ascii=False)
        request_url = f"{url}?item_id={mla_id}&verbose=true"

        return f"""
        <div class="card bg-secondary text-light mt-4">
          <div class="card-header"><strong>🚚 Costo de envío (shipping_options/free)</strong></div>
          <div class="card-body">
            <p class="small text-warning mb-2">seller_id={seller_id} · <code>{request_url}</code></p>
            <table class="table table-dark table-sm align-middle">
              <tbody>
                <tr><td><strong>list_cost</strong> (a item.price, sin item_price: lo guardado va a sale_price y por tramo)</td><td>{list_cost} {currency_id or ""}</td></tr>
                <tr><td>billable_weight</td><td>{billable_weight}</td></tr>
                <tr><td>discount.promoted_amount</td><td>{promoted_amount}</td></tr>
                <tr><td>discount.rate</td><td>{rate}</td></tr>
                <tr><td>discount.type</td><td>{dtype}</td></tr>
              </tbody>
            </table>
            <details><summary class="small">Ver JSON completo</summary>
              <pre class="small bg-dark p-2 mt-2" style="white-space:pre-wrap;">{raw_json}</pre>
            </details>
          </div>
        </div>
        """
    except Exception as e:
        return f"<div class='alert alert-warning'>⚠️ Error obteniendo costo de envío: {e}</div>"


@app.route("/consulta", methods=["GET", "POST"])
def consulta():
    item_id = None
    mode = "items"
    data = None
    error = None

    if request.method == "POST":
        item_id = request.form.get("item_id")
        mode = request.form.get("mode", "price_to_win")

        if item_id:
            if mode == "items":
                resource = f"/items/{item_id}"
            elif mode == "price_to_win":
                resource = f"/items/{item_id}/price_to_win?version=v2"
            elif mode == "catalog_cards":
                # 👉 redirección al nuevo endpoint
                return redirect(f"/itemsByCatalogCards?product_id={item_id}")
            elif mode == "catalog_competition":
                # Render inline: ejecutamos la lógica acá y la embebemos abajo
                try:
                    token = get_token()
                    headers = {"Authorization": f"Bearer {token}"}
                    inline_body, inline_status = _build_catalog_competition_view(
                        item_id, headers, output="html"
                    )
                    catalog_inline_html = inline_body
                except Exception as e:
                    error = str(e)
                    catalog_inline_html = None

            if mode in ("items", "price_to_win"):
                try:
                    token = get_token()
                    headers = {"Authorization": f"Bearer {token}"}
                    res = ml_api_get(f"https://api.mercadolibre.com{resource}", headers=headers)
                    data = res.json()
                    shipping_cost_html = _render_shipping_cost_section(item_id, data, headers)
                except Exception as e:
                    error = str(e)

    # render HTML
    html_parts = [
        f"""
        <html>
        <head>
            <title>Consultas ML API</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
            <link rel="apple-touch-icon" href={FAVICON_DIR}>
        </head>
        <body class="bg-dark text-light p-3" data-bs-theme="dark">
            <div class="container">
            <h2 class="mb-3">🔍 Consulta manual de MLA</h2>
            <form method="POST" class="mb-4">
            <div class="input-group mb-3">
                <input type="text" class="form-control" name="item_id" placeholder="Ej: MLA123456 o PROD12345" required>
                <select class="form-select" name="mode">
                <option value="items" {"selected" if mode == "items" else ""}>Consulta Items</option>
                <option value="price_to_win" {"selected" if mode == "price_to_win" else ""}>Consulta Price to Win</option>
                <option value="catalog_cards" {"selected" if mode == "catalog_cards" else ""}>Consulta Items por Catálogo</option>
                <option value="catalog_competition" {"selected" if mode == "catalog_competition" else ""}>Competencia en Catálogo (PDP)</option>
                </select>
                <button class="btn btn-primary" type="submit">Consultar</button>
            </div>
            </form>
        """
    ]

    if error:
        html_parts.append(f"<div class='alert alert-danger'>❌ Error: {error}</div>")

    if data:
        html_parts.append(render_ml_view(resource, data))
        if 'shipping_cost_html' in locals() and shipping_cost_html:
            html_parts.append(shipping_cost_html)
    elif 'catalog_inline_html' in locals() and catalog_inline_html:
        html_parts.append(catalog_inline_html)

    html_parts.append("""
            </div>
            <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
        </body></html>
    """)

    return "".join(html_parts)


# frontend
@app.route("/")
def index():
    return send_from_directory("frontend/dist", "index.html")

@app.route("/<path:path>")
def assets(path):
    return send_from_directory("frontend/dist", path)

# DESACTIVADA POR FILTRACION DE INFRAESTRUCTURA. No borrar: sirve para debug local.
#
# Devolvia nombre de base, usuario, host y puerto de Postgres sin autenticacion
# sobre un dominio publico. No entrega credenciales, pero le regala a un atacante
# el mapa de la infraestructura y confirma que el host es alcanzable.
#
# Descomentar SOLO en local y volver a comentar antes de deployar.
#
# @app.route("/debug/dbinfo")
# def debug_dbinfo():
#     try:
#         with db_cursor() as cur:
#             cur.execute("SELECT current_database(), current_user, inet_server_addr(), inet_server_port();")
#             db, user, host, port = cur.fetchone()
#
#             cur.execute("""
#                 SELECT COUNT(*)
#                 FROM webhooks
#                 WHERE resource LIKE '/items/MLA2243355590%%'
#             """)
#             count = cur.fetchone()[0]
#
#         return jsonify({
#             "db": db,
#             "user": user,
#             "host": str(host),
#             "port": port,
#             "webhooks_for_item": count
#         })
#     except Exception as e:
#         return jsonify({"error": str(e)}), 500

# Headers tipo navegador
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.mercadolibre.com.ar/",
    "Origin": "https://www.mercadolibre.com.ar",
}


@app.route("/catalogByEan")
def catalog_by_ean():
    site = request.args.get("site", "MLA")
    ean = request.args.get("ean")
    if not ean:
        return "Falta parámetro 'ean'", 400

    try:
        token = get_token()
        headers = {**BROWSER_HEADERS, "Authorization": f"Bearer {token}"}

        # Intento oficial
        url1 = f"https://api.mercadolibre.com/products/search?site_id={site}&product_identifier={ean}"
        r1 = ml_api_get(url1, headers=headers)
        if r1.ok:
            data = r1.json()
        else:
            # Fallback: search por q=
            url2 = f"https://api.mercadolibre.com/sites/{site}/search?q={ean}&limit=15"
            r2 = ml_api_get(url2, headers=headers)
            if not r2.ok:
                return f"❌ Error {r2.status_code}: {r2.text}", r2.status_code
            d2 = r2.json()
            hit = next((res for res in d2.get("results", []) if res.get("catalog_product_id")), None)
            data = {"results": [{"id": hit["catalog_product_id"]}]} if hit else {"results": []}

        body = render_json_as_html(data)
        final_html = f"""
        <html>
          <head>
            <meta charset="utf-8">
            <title>Catalog by EAN</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
          </head>
          <body class="bg-dark text-light p-3" data-bs-theme="dark">
            <h3>📦 Catálogo por EAN</h3>
            {body}
          </body>
        </html>
        """
        return final_html, 200
    except Exception as e:
        return f"❌ Error: {e}", 500


@app.route("/itemsByCatalog")
def items_by_catalog():
    product_id = request.args.get("product_id")
    if not product_id:
        return "Falta parámetro 'product_id'", 400

    try:
        token = get_token()
        headers = {**BROWSER_HEADERS, "Authorization": f"Bearer {token}"}
        url = f"https://api.mercadolibre.com/products/{product_id}/items"
        res = ml_api_get(url, headers=headers)
        data = res.json()

        # ⚡ si piden json plano devolvemos directo
        if request.args.get("format") == "json":
            return jsonify(data)

        body = render_json_as_html(data)
        final_html = f"""
        <html>
          <head>
            <meta charset="utf-8">
            <title>Items by Catalog</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
          </head>
          <body class="bg-dark text-light p-3" data-bs-theme="dark">
            <h3>🛒 Publicaciones del catálogo</h3>
            {body}
          </body>
        </html>
        """
        return final_html, res.status_code
    except Exception as e:
        return f"❌ Error: {e}", 500
    
@app.route("/itemsByCatalogCards")
def items_by_catalog_cards():
    product_id = request.args.get("product_id")
    if not product_id:
        return "Falta parámetro 'product_id'", 400

    try:
        token = get_token()
        headers = {"Authorization": f"Bearer {token}"}

        # --- Card general con datos del producto ---
        url_product = f"https://api.mercadolibre.com/products/{product_id}"
        res_product = ml_api_get(url_product, headers=headers)
        product_data = res_product.json()
        title = product_data.get("name", f"Producto {product_id}")
        thumbnail = (product_data.get("pictures") or [{}])[0].get("url", "")

        product_card = f"""
        <div class="card bg-dark text-light border-info mb-4">
          <div class="row g-0">
            <div class="col-md-3 d-flex align-items-center justify-content-center p-2">
              <img src="{thumbnail}" alt="{title}" class="img-fluid rounded-start" style="max-height: 120px; object-fit: cover;" />
            </div>
            <div class="col-md-9">
              <div class="card-body">
                <h4 class="card-title">{title}</h4>
                <p class="card-text"><small class="text-muted">Catálogo {product_id}</small></p>
              </div>
            </div>
          </div>
        </div>
        """

        # --- Publicaciones asociadas ---
        url_items = f"https://api.mercadolibre.com/products/{product_id}/items"
        res_items = ml_api_get(url_items, headers=headers)
        data = res_items.json()

        # ⚡ Si piden JSON plano, cortamos acá y devolvemos directo
        if request.args.get("format") == "json":
            return jsonify({
                "product": product_data,
                "items": data.get("results", [])
            })

        cards = []
        for item in data.get("results", []):
            item_id = item.get("item_id")
            price = item.get("price")
            currency = item.get("currency_id", "")
            warranty = item.get("warranty", "—")
            seller_id = item.get("seller_id")

            # nickname del seller
            nickname = seller_id
            try:
                u = f"https://api.mercadolibre.com/users/{seller_id}"
                r_user = ml_api_get(u, headers=headers)
                if r_user.ok:
                    nickname = r_user.json().get("nickname", seller_id)
            except Exception:
                pass

            permalink = f"https://articulo.mercadolibre.com.ar/{item_id}"

            cards.append(f"""
              <div class="col-md-4 mb-3">
                <div class="card bg-dark text-light border-secondary h-100">
                  <div class="card-body">
                    <h5 class="card-title">
                      <a href="{permalink}" target="_blank" class="text-decoration-none text-light">{item_id}</a>
                    </h5>
                    <p class="card-text">{currency} {price:,.0f}</p>
                    <p class="card-text"><small>Vendedor: {nickname}</small></p>
                    <p class="card-text"><small>{warranty}</small></p>
                  </div>
                </div>
              </div>
            """)

        body = f"""
        <div class="container">
          {product_card}
          <h5 class="mb-3">🛒 Publicaciones asociadas</h5>
          <div class="row">
            {''.join(cards)}
          </div>
        </div>
        """

        html = f"""
        <html>
          <head>
            <meta charset="utf-8">
            <title>Items by Catalog</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
          </head>
          <body class="bg-dark text-light p-3" data-bs-theme="dark">
            {body}
          </body>
        </html>
        """
        return html, 200

    except Exception as e:
        return f"❌ Error: {e}", 500

    
def _seller_cache_get(seller_id):
    """Returns (nickname, payload) from ml_sellers cache, or (None, None) on miss/error."""
    try:
        with db_cursor() as cur:
            cur.execute(
                "SELECT nickname, payload FROM ml_sellers WHERE seller_id = %s",
                (seller_id,),
            )
            row = cur.fetchone()
            if row:
                return row[0], row[1]
    except Exception as e:
        print(f"⚠️ seller cache get error for {seller_id}: {e}")
    return None, None


def _seller_cache_put(seller_id, nickname, payload):
    """Upsert seller into ml_sellers. Best-effort: swallows errors so it never breaks the request."""
    try:
        with db_cursor() as cur:
            cur.execute(
                """
                INSERT INTO ml_sellers (seller_id, nickname, payload)
                VALUES (%s, %s, %s)
                ON CONFLICT (seller_id) DO UPDATE
                    SET nickname = EXCLUDED.nickname,
                        payload = EXCLUDED.payload,
                        fetched_at = NOW()
                """,
                (seller_id, nickname, Json(payload)),
            )
    except Exception as e:
        print(f"⚠️ seller cache put error for {seller_id}: {e}")


def _process_competitor_item(it):
    """Curate raw fields from /products/{id}/items into something the frontend can use directly.

    Returns a dict with: item_id, seller_id, listing_type_id, listing_label,
    installments, price, original_price, currency_id, shipping_badges, tags, permalink.

    Notes:
      - listing_label: gold_special → "Clásica"; gold_pro → "Premium · N cuotas"
        where N is inferred from tags (12x_campaign / 9x_campaign / 3x_campaign).
        If gold_pro and none of those tags, defaults to 6 cuotas.
      - shipping_badges: ["FULL"] when shipping.logistic_type == "fulfillment",
        ["FLEX"] when "self_service" or "cross_docking". May extend later.
    """
    listing_type = it.get("listing_type_id")
    tags = it.get("tags") or []
    shipping = it.get("shipping") or {}

    if listing_type == "gold_special":
        listing_label = "Clásica"
        installments = None
    elif listing_type == "gold_pro":
        if "12x_campaign" in tags:
            installments = 12
        elif "9x_campaign" in tags:
            installments = 9
        elif "3x_campaign" in tags:
            installments = 3
        else:
            installments = 6
        listing_label = f"Premium · {installments} cuotas"
    else:
        listing_label = listing_type or "—"
        installments = None

    shipping_badges = []
    logistic_type = (shipping.get("logistic_type") or "").lower()
    if logistic_type == "fulfillment":
        shipping_badges.append("FULL")
    elif logistic_type == "self_service":
        shipping_badges.append("FLEX")
    elif logistic_type == "cross_docking":
        shipping_badges.append("ENCOMIENDA")

    return {
        "item_id": it.get("item_id"),
        "seller_id": it.get("seller_id"),
        "listing_type_id": listing_type,
        "listing_label": listing_label,
        "installments": installments,
        "price": it.get("price"),
        "original_price": it.get("original_price"),
        "currency_id": it.get("currency_id"),
        "shipping_badges": shipping_badges,
        "tags": tags,
        "permalink": it.get("permalink"),
    }


def _build_catalog_competition_view(raw_input, headers, output="html"):
    """
    Builds the /catalogCompetition view from a raw input (MLA item id or PROD catalog id).

    output:
      - "html" → returns (body_html_str, status). Body is HTML sin <html> wrap.
      - "json" → returns (jsonify response, status) with raw upstream payloads.
      - "processed" → returns (jsonify response, status) with curated/processed data
                      shaped for external consumers.
    """
    raw_input = (raw_input or "").strip()
    if not raw_input:
        return "<div class='alert alert-warning m-4'>Falta parámetro 'input'</div>", 400

    # 1) Resolver catalog_product_id: probar como item primero, fallback a product
    catalog_product_id = None
    res_item = ml_api_get(f"https://api.mercadolibre.com/items/{raw_input}", headers=headers)
    if res_item.ok:
        item_json = res_item.json()
        catalog_product_id = item_json.get("catalog_product_id")
        if not catalog_product_id:
            return (
                f"<div class='alert alert-warning m-4'>⚠️ El item <strong>{raw_input}</strong> "
                f"no es publicación de catálogo (no tiene <code>catalog_product_id</code>).</div>",
                400,
            )
    else:
        catalog_product_id = raw_input

    # 2) Datos del PDP (incluye buy_box_winner)
    res_product = ml_api_get(
        f"https://api.mercadolibre.com/products/{catalog_product_id}", headers=headers
    )
    if not res_product.ok:
        return (
            f"<div class='alert alert-danger m-4'>❌ No se pudo obtener PDP "
            f"<strong>{catalog_product_id}</strong>: {res_product.text}</div>",
            res_product.status_code,
        )
    product_data = res_product.json()
    title = product_data.get("name", f"Producto {catalog_product_id}")
    thumbnail = (product_data.get("pictures") or [{}])[0].get("url", "")
    buy_box_winner = product_data.get("buy_box_winner") or {}
    winner_item_id = buy_box_winner.get("item_id")

    # 3) Competidores en el PDP
    res_items = ml_api_get(
        f"https://api.mercadolibre.com/products/{catalog_product_id}/items", headers=headers
    )
    if not res_items.ok:
        return (
            f"<div class='alert alert-danger m-4'>❌ No se pudieron obtener competidores: "
            f"{res_items.text}</div>",
            res_items.status_code,
        )
    competitors = res_items.json().get("results", [])

    # 4) Fan-out: lookup de seller con cache (DB + per-request)
    users_raw = {}
    enriched = []
    for it in competitors:
        seller_id = it.get("seller_id")
        user_data = None
        nickname = seller_id

        if seller_id is not None:
            if seller_id in users_raw:
                user_data = users_raw[seller_id]
            else:
                cached_nick, cached_payload = _seller_cache_get(seller_id)
                if cached_payload is not None:
                    user_data = cached_payload
                    users_raw[seller_id] = user_data
                else:
                    try:
                        r_user = ml_api_get(
                            f"https://api.mercadolibre.com/users/{seller_id}", headers=headers
                        )
                        if r_user.ok:
                            user_data = r_user.json()
                            users_raw[seller_id] = user_data
                            _seller_cache_put(
                                seller_id,
                                user_data.get("nickname"),
                                user_data,
                            )
                    except Exception:
                        pass

            if user_data:
                nickname = user_data.get("nickname", seller_id)

        enriched.append({
            "item": it,
            "nickname": nickname,
            "user": user_data,
            "processed": _process_competitor_item(it),
        })

    # 4b) Short-circuit: respuesta JSON
    if output == "json":
        return jsonify({
            "catalog_product_id": catalog_product_id,
            "product": product_data,
            "items": competitors,
            "users": users_raw,
        }), 200

    if output == "processed":
        return jsonify({
            "catalog_product_id": catalog_product_id,
            "product": {
                "id": catalog_product_id,
                "name": title,
                "thumbnail": thumbnail,
                "buy_box_winner_item_id": winner_item_id,
            },
            "competitors": [
                {
                    **row["processed"],
                    "nickname": row["nickname"],
                    "is_winner": row["processed"].get("item_id") == winner_item_id,
                }
                for row in enriched
            ],
        }), 200

    # 5) Render del body HTML (sin wrap <html>)
    def _fmt_money(val, currency="ARS"):
        try:
            n = int(round(float(val)))
            return f"{currency} {n:,}".replace(",", ".")
        except Exception:
            return "—"

    winner_url = (
        f"https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{winner_item_id}"
        if winner_item_id else f"https://www.mercadolibre.com.ar/p/{catalog_product_id}"
    )

    product_card = f"""
    <div class="card bg-dark text-light border-info mb-4">
      <div class="row g-0">
        <div class="col-md-3 d-flex align-items-center justify-content-center p-2">
          <img src="{thumbnail}" alt="{title}" class="img-fluid rounded-start" style="max-height: 140px; object-fit: cover;" />
        </div>
        <div class="col-md-9">
          <div class="card-body">
            <h4 class="card-title">{title}</h4>
            <p class="card-text mb-1"><small class="text-muted">Catálogo {catalog_product_id} · {len(enriched)} competidores</small></p>
            <p class="card-text mb-0">
              <strong>🏆 Buy Box Winner:</strong>
              {f'<a href="{winner_url}" target="_blank" rel="noopener noreferrer">{winner_item_id}</a>' if winner_item_id else '—'}
            </p>
          </div>
        </div>
      </div>
    </div>
    """

    cards = []
    for row in enriched:
        proc = row["processed"]
        nickname = row["nickname"]
        it_id = proc.get("item_id")
        currency = proc.get("currency_id") or "ARS"
        price = proc.get("price")
        original_price = proc.get("original_price")
        listing_label = proc.get("listing_label") or "—"
        shipping_badges = proc.get("shipping_badges") or []

        is_winner = it_id == winner_item_id
        border_cls = "border-success" if is_winner else "border-secondary"
        winner_badge = "<span class='badge bg-success ms-2'>🏆 Ganador</span>" if is_winner else ""

        pdp_link = f"https://www.mercadolibre.com.ar/p/{catalog_product_id}?pdp_filters=item_id:{it_id}"

        # Precio: si hay original_price > price, mostrar tachado arriba
        try:
            show_strike = (
                original_price is not None
                and price is not None
                and float(original_price) > float(price)
            )
        except Exception:
            show_strike = False
        strike_html = (
            f"<div class='text-muted small text-decoration-line-through'>"
            f"{_fmt_money(original_price, currency)}</div>"
            if show_strike else ""
        )

        def _ship_badge(b):
            if b == "FULL":
                return f"<span class='badge bg-warning text-dark me-1'>{b}</span>"
            if b == "FLEX":
                return f"<span class='badge bg-info text-dark me-1'>{b}</span>"
            if b == "ENCOMIENDA":
                return f"<span class='badge bg-secondary me-1'>{b}</span>"
            return f"<span class='badge bg-light text-dark me-1'>{b}</span>"
        ship_html = "".join(_ship_badge(b) for b in shipping_badges)

        cards.append(f"""
          <div class="col-md-6 col-lg-4 mb-3">
            <div class="card bg-dark text-light {border_cls} h-100">
              <div class="card-header">
                <strong>{nickname}</strong>{winner_badge}
              </div>
              <div class="card-body">
                <div class="mb-2">
                  <a href="{pdp_link}" target="_blank" rel="noopener noreferrer" class="text-info">{it_id}</a>
                </div>
                <div class="mb-2">
                  <span class="badge bg-secondary">{listing_label}</span>
                  {ship_html}
                </div>
                {strike_html}
                <div><strong>Precio:</strong> {_fmt_money(price, currency)}</div>
              </div>
            </div>
          </div>
        """)

    body = f"""
    <div class="container">
      <h2 class="mb-3">⚔️ Competencia en Catálogo (PDP)</h2>
      {product_card}
      <h5 class="mb-3">🛒 Competidores</h5>
      <div class="row">
        {''.join(cards) if cards else "<div class='alert alert-secondary'>Sin competidores en este PDP.</div>"}
      </div>
    </div>
    """
    return body, 200


@app.route("/catalogCompetition")
def catalog_competition():
    raw_input = (request.args.get("input") or "").strip()
    if not raw_input:
        return "Falta parámetro 'input'", 400

    try:
        token = get_token()
        headers = {"Authorization": f"Bearer {token}"}
        fmt = request.args.get("format")
        output = "json" if fmt == "json" else "processed" if fmt == "processed" else "html"
        body, status = _build_catalog_competition_view(raw_input, headers, output)
        if output != "html":
            return body, status
        html = f"""
        <html>
          <head>
            <meta charset="utf-8">
            <title>Competencia en Catálogo · {raw_input}</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
          </head>
          <body class="bg-dark text-light p-3" data-bs-theme="dark">
            {body}
          </body>
        </html>
        """
        return html, status
    except Exception as e:
        return f"<div class='alert alert-danger m-4'>❌ Error: {e}</div>", 500

@app.route("/seller")
def get_seller():
    seller_id = request.args.get("id")
    if not seller_id:
        return "Falta parámetro 'id'", 400
    try:
        token = get_token()
        headers = {"Authorization": f"Bearer {token}"}
        url = f"https://api.mercadolibre.com/users/{seller_id}"
        res = ml_api_get(url, headers=headers)
        data = res.json()

        body = render_json_as_html(data)
        html = f"""
        <html>
          <head>
            <meta charset="utf-8">
            <title>Seller {seller_id}</title>
            <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
            <link rel="icon" href={FAVICON_DIR}>
          </head>
          <body class="bg-dark text-light p-3" data-bs-theme="dark">
            <h3>🛍️ Información del vendedor {seller_id}</h3>
            {body}
          </body>
        </html>
        """
        return html, res.status_code
    except Exception as e:
        return f"❌ Error: {e}", 500

# DESACTIVADA POR EXPOSICION DE CREDENCIAL. No borrar: sirve para debug local.
#
# Esta ruta devolvia el access_token de ML en texto plano, sin autenticacion,
# sobre un dominio publico. Cualquiera con la URL podia sacar el token y operar
# la cuenta del vendedor: escribir precios, editar publicaciones, crear envios.
# Se verifico desde una maquina externa sin credenciales: devolvia el token.
#
# Si hace falta para debuggear, descomentarla SOLO en local y volver a
# comentarla antes de deployar. Si alguna vez se necesita en produccion, no
# alcanza con descomentar: hay que ponerle autenticacion y no devolver el token
# entero.
#
# @app.route("/debug/token")
# def debug_token():
#     try:
#         token = get_token()
#         return jsonify({
#             "access_token": token,
#             "expires_at": EXPIRATION,
#             "expires_in_seconds": int(EXPIRATION - time.time())
#         })
#     except Exception as e:
#         return jsonify({"error": str(e)}), 500


# -------------------------------------------------------------
# Central de Promociones (Seller Promotions API v2) — Fase 1
# Endpoints JSON en vivo para consumir desde pricing-app.
# Reusan get_token() + ml_api_get(). Un unico vendedor:
# seller_id sale de ml_tokens.user_id (fila id=1).
# -------------------------------------------------------------
def _promos_seller_id():
    with db_cursor() as cur:
        cur.execute("SELECT user_id FROM ml_tokens WHERE id = 1")
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else None


def _ml_promos_get(resource, extra_params=None):
    """GET a la API de seller-promotions forzando app_version=v2.
    Hace passthrough de los query params del cliente (menos app_version).
    Devuelve (payload, status_code)."""
    token = get_token()
    params = {k: v for k, v in request.args.items() if k != "app_version"}
    if extra_params:
        params.update(extra_params)
    params["app_version"] = "v2"
    res = ml_api_get(
        f"https://api.mercadolibre.com{resource}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
    )
    try:
        return res.json(), res.status_code
    except Exception:
        return {"error": "respuesta no-JSON de ML", "raw": res.text}, res.status_code


def _promo_num(v):
    """Convierte a float o None (para columnas NUMERIC)."""
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _upsert_item_promo(cur, mla, promo_key, promo_type, sub_type, entry):
    """Upsert de una fila de ml_item_promotions. Devuelve True si la fila es nueva
    o cambio su status o su price.

    updated_at se mueve SOLO en ese caso: pricing-app lo lee como "esta promo
    cambio" (su cron toma las filas con updated_at posterior a su marca, y lo usa
    como hora de activacion frente a un precio manual). Moverlo en cada pasada
    hacia que cada reconcile pareciera una novedad. El resto de las columnas
    (payload, minimos, sugerido) se refresca igual, sin mover updated_at.
    El RETURNING compara con NOW(), que es fijo dentro de la transaccion."""
    cur.execute("""
        INSERT INTO ml_item_promotions (
            mla, promotion_id, promotion_type, sub_type, status,
            original_price, price, min_discounted_price, max_discounted_price,
            suggested_discounted_price, payload, updated_at
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
        ON CONFLICT (mla, promotion_id) DO UPDATE SET
            promotion_type = EXCLUDED.promotion_type,
            sub_type = EXCLUDED.sub_type,
            status = EXCLUDED.status,
            original_price = EXCLUDED.original_price,
            price = EXCLUDED.price,
            min_discounted_price = EXCLUDED.min_discounted_price,
            max_discounted_price = EXCLUDED.max_discounted_price,
            suggested_discounted_price = EXCLUDED.suggested_discounted_price,
            payload = EXCLUDED.payload,
            updated_at = CASE WHEN ml_item_promotions.status IS DISTINCT FROM EXCLUDED.status
                              OR ml_item_promotions.price IS DISTINCT FROM EXCLUDED.price
                              THEN NOW() ELSE ml_item_promotions.updated_at END
        RETURNING updated_at = NOW();
    """, (
        mla, promo_key, promo_type, sub_type, entry.get("status"),
        _promo_num(entry.get("original_price")), _promo_num(entry.get("price")),
        _promo_num(entry.get("min_discounted_price")),
        _promo_num(entry.get("max_discounted_price")),
        _promo_num(entry.get("suggested_discounted_price")), Json(entry),
    ))
    row = cur.fetchone()
    return bool(row and row[0])


def _persist_promotions(data):
    """Write-through best-effort: catalogo de promos del vendedor -> ml_promotions.
    Nunca rompe la respuesta en vivo: loguea y sigue si la DB falla."""
    try:
        results = data.get("results") if isinstance(data, dict) else None
        if not results:
            return
        with db_cursor() as cur:
            for p in results:
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                cur.execute("""
                    INSERT INTO ml_promotions (
                        promotion_id, promotion_type, sub_type, status, name,
                        start_date, finish_date, deadline_date, payload, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                    ON CONFLICT (promotion_id) DO UPDATE SET
                        promotion_type = EXCLUDED.promotion_type,
                        sub_type = EXCLUDED.sub_type,
                        status = EXCLUDED.status,
                        name = EXCLUDED.name,
                        start_date = EXCLUDED.start_date,
                        finish_date = EXCLUDED.finish_date,
                        deadline_date = EXCLUDED.deadline_date,
                        payload = EXCLUDED.payload,
                        updated_at = NOW();
                """, (
                    p.get("id"), p.get("type"), p.get("sub_type"), p.get("status"),
                    p.get("name"), p.get("start_date"), p.get("finish_date"),
                    p.get("deadline_date"), Json(p),
                ))
    except Exception as e:
        print("⚠️ write-through ml_promotions fallo:", e)


def _persist_item_promos(mla, data):
    """Write-through: promos (candidate/started) de un item -> ml_item_promotions.
    Devuelve True si alguna fila es nueva o cambio su status o su price."""
    cambio = False
    try:
        if not isinstance(data, list):
            return False
        # Una entrada por key (gana la ultima, que es lo que quedaria igual en la
        # tabla): dos upserts de la misma fila en una transaccion hacian que el
        # segundo viera el updated_at = NOW() del primero y reportara un cambio.
        por_key = {}
        for e in data:
            if not isinstance(e, dict):
                continue
            promo_key = e.get("id") or e.get("type")  # PRICE_DISCOUNT no trae id
            if promo_key:
                por_key[promo_key] = e
        if not por_key:
            return False
        with db_cursor() as cur:
            for promo_key, e in por_key.items():
                if _upsert_item_promo(cur, mla, promo_key, e.get("type"), e.get("sub_type"), e):
                    cambio = True
    except Exception as ex:
        print("⚠️ write-through ml_item_promotions (item) fallo:", ex)
        return False
    return cambio


def _persist_promo_items(promo_id, promotion_type, data):
    """Write-through: items dentro de una promo -> ml_item_promotions."""
    try:
        results = data.get("results") if isinstance(data, dict) else None
        if not results:
            return
        with db_cursor() as cur:
            for e in results:
                if not isinstance(e, dict) or not e.get("id"):
                    continue
                _upsert_item_promo(cur, e.get("id"), promo_id, promotion_type,
                                   e.get("sub_type"), e)
    except Exception as ex:
        print("⚠️ write-through ml_item_promotions (promo) fallo:", ex)


def _promo_resource_mla(resource):
    """Extrae el MLA embebido en un resource de seller-promotions.
    Ej: /seller-promotions/offers/OFFER-MLA1632687413-111 -> MLA1632687413,
    /seller-promotions/candidates/CANDIDATE-MLA1807356285-71690560920 -> MLA1807356285."""
    last = (resource or "").rstrip("/").split("/")[-1]
    for part in last.split("-"):
        if part.startswith("MLA"):
            return part
    return None


def _promos_api_get(resource, extra_params=None):
    """GET request-free (sin contexto Flask) a seller-promotions con app_version=v2.
    extra_params: dict opcional (promotion_type, limit, search_after, offset...) que
    requests URL-encodea. Usable desde el worker y el backfill."""
    token = get_token()
    params = {"app_version": "v2"}
    if extra_params:
        params.update(extra_params)
    return ml_api_get(
        f"https://api.mercadolibre.com{resource}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
    )


# Estados "vivos" que el close-set de reconcile_item_promotions baja a 'finished'.
_PROMO_ACTIVE_STATUSES = ("candidate", "started", "pending")


def reconcile_item_promotions(mla):
    """Reconcilia TODAS las promos de un MLA via /seller-promotions/items/{mla}
    y persiste con precios (reusa _persist_item_promos). Lo usa worker_promos.
    Cierra el set completo: ante un 200 con cuerpo lista (incluso vacia), baja a
    'finished' las filas 'candidate'/'started'/'pending' de este MLA que ML ya no
    reporta (el item salio de esa promo o esta vencio), para no dejar promos
    aplicables pegadas. Cuerpo que no es lista o respuesta no-200: no cierra nada."""
    res = _promos_api_get(f"/seller-promotions/items/{mla}")
    if res.status_code != 200:
        print(f"⚠️ reconcile promos {mla} -> ML {res.status_code}")
        # El motivo se guarda aparte para que quien lo necesite lo lea, sin
        # cambiar el booleano: worker_promos.py hace `if reconcile(...)`.
        try:
            cuerpo = res.json()
        except Exception:
            cuerpo = {}
        reconcile_item_promotions.ultimo_error = {
            "ml_status": res.status_code,
            "reason": (cuerpo.get("message") if isinstance(cuerpo, dict) else None)
                      or f"ML respondio {res.status_code}",
        }
        return False
    data = res.json()
    reconcile_item_promotions.ultimo_error = None
    cambio = bool(_persist_item_promos(mla, data))
    # Fail-safe: solo se cierra si el cuerpo es una lista (incluida la vacia = el
    # item no tiene promos). Cualquier otra forma es inesperada: no se cierra nada.
    if isinstance(data, list):
        # Misma derivacion de key que _persist_item_promos (lo recien upserteado
        # no se puede cerrar).
        current = [k for k in ((e.get("id") or e.get("type")) for e in data if isinstance(e, dict)) if k]
        try:
            with db_cursor() as cur:
                cur.execute(
                    "UPDATE ml_item_promotions SET status='finished', updated_at=NOW() "
                    "WHERE mla=%s AND status = ANY(%s) AND NOT (promotion_id = ANY(%s))",
                    (mla, list(_PROMO_ACTIVE_STATUSES), current),
                )
                if (getattr(cur, "rowcount", 0) or 0) > 0:
                    cambio = True
        except Exception as e:
            print("⚠️ reconcile close-set fallo:", e)
    if cambio:
        notificar_recompute_precios(mla)
    return True


# -------------------------------------------------------------
# Aviso a pricing-app: recalcular ya los precios de un item
# -------------------------------------------------------------
# Cuando el espejo de promos de un MLA cambia de verdad (estado o precio, o una
# promo cerrada), pricing-app recalcula las columnas de precio del item con la
# misma regla que usa al aplicar una promo desde su panel. Sin este aviso se
# enteraba solo por su cron de 3 veces por dia.
#
# Best-effort: si pricing no contesta, no se reintenta ni se propaga; su cron
# lo levanta igual. Va con el mismo usuario de servicio (y token) que el ping de
# actividad. Sin URL propia se arma con el host del ping, que es pricing-app;
# sin ninguna de las dos, no se avisa.
PROMO_RECOMPUTE_URL = os.getenv("PROMO_RECOMPUTE_URL")
_PROMO_RECOMPUTE_PATH = "/api/promociones/recompute-precios"
PROMO_RECOMPUTE_TIMEOUT = (2, 3)
# Tras un fallo de pricing (caido, timeout o 5xx) no se avisa por este rato: con
# pricing caido cada aviso le sumaba hasta 5 s al worker de promos. Lo que no se
# avisa lo levanta el cron de pricing. Un 4xx no pausa: es un problema de ese
# aviso, no de pricing.
PROMO_RECOMPUTE_PAUSA_TRAS_FALLO = 60
_recompute_pausa_hasta = 0.0
# Ultimo aviso, para diagnostico (mismo motivo que _ultimo_ping).
_ultimo_recompute = None


def _promo_recompute_url():
    if PROMO_RECOMPUTE_URL:
        return PROMO_RECOMPUTE_URL
    if not ACTIVITY_PING_URL:
        return None
    try:
        partes = urlsplit(ACTIVITY_PING_URL)
    except ValueError:
        return None
    if not partes.scheme or not partes.netloc:
        return None
    return f"{partes.scheme}://{partes.netloc}{_PROMO_RECOMPUTE_PATH}"


def notificar_recompute_precios(mla):
    """Pide a pricing-app que recalcule los precios del item de `mla`. Nunca levanta."""
    global _ultimo_recompute, _recompute_pausa_hasta
    url = _promo_recompute_url()
    if not url:
        return
    if time.monotonic() < _recompute_pausa_hasta:
        return
    headers = {"Authorization": f"Bearer {ACTIVITY_PING_TOKEN}"} if ACTIVITY_PING_TOKEN else {}
    try:
        res = requests.post(url, json={"mlas": [mla]}, headers=headers, timeout=PROMO_RECOMPUTE_TIMEOUT)
        _ultimo_recompute = {
            "cuando": datetime.now(ZoneInfo("UTC")).isoformat(),
            "mla": mla,
            "status": res.status_code,
            "error": None,
        }
        if res.status_code >= 500:
            _recompute_pausa_hasta = time.monotonic() + PROMO_RECOMPUTE_PAUSA_TRAS_FALLO
        if res.status_code >= 400:
            # El token nunca va al log.
            print(f"⚠️ Aviso de recompute de precios rechazado ({mla}): status={res.status_code}")
    except Exception as e:
        _recompute_pausa_hasta = time.monotonic() + PROMO_RECOMPUTE_PAUSA_TRAS_FALLO
        _ultimo_recompute = {
            "cuando": datetime.now(ZoneInfo("UTC")).isoformat(),
            "mla": mla,
            "status": None,
            "error": _sin_token(str(e)),
        }
        print(f"⚠️ Aviso de recompute de precios fallido ({mla}): {_sin_token(str(e))}")


def _process_promotion_webhook(resource):
    """Router de webhooks seller-promotions. Best-effort, nunca rompe el webhook.
    candidates y offers van por el mismo camino: encolan el MLA en un set redis y
    worker_promos corre reconcile_item_promotions (upsert completo con precios +
    close-set). Un candidate NO se procesa en linea: un upsert de solo estado
    dejaba el precio y el payload viejos con updated_at recien puesto.
    Sin redis no hay set de sucios: el reconcile completo corre en linea para no
    perder el aviso en silencio."""
    if not PROMOS_WEBHOOK_ENABLED:
        return
    try:
        if "/candidates/" in resource or "/offers/" in resource:
            mla = _promo_resource_mla(resource)
            if not mla:
                return
            if _redis_client is not None:
                _redis_client.sadd(PROMOS_DIRTY_SET_KEY, mla)
            else:
                print(f"⚠️ promo webhook sin redis: reconcile en linea de {mla}")
                reconcile_item_promotions(mla)
    except Exception as e:
        print("⚠️ promo webhook fallo:", e)


@app.route("/api/promociones", methods=["GET"])
def api_promociones():
    """Lista todas las promociones del vendedor (Central de Promociones v2).
    Passthrough de GET /seller-promotions/users/{seller_id}.
    Filtros/paginacion de ML via query params (status, promotion_type, limit, offset, search_after...)."""
    try:
        seller_id = _promos_seller_id()
        if seller_id is None:
            return jsonify({"error": "seller_id no disponible (ml_tokens.user_id fila id=1)"}), 500
        data, status = _ml_promos_get(f"/seller-promotions/users/{seller_id}")
        if status == 200:
            _persist_promotions(data)
        return jsonify(data), status
    except Exception as e:
        print("❌ Error en /api/promociones:", e)
        return jsonify({"error": str(e)}), 500


@app.route("/api/promociones/<promo_id>/items", methods=["GET"])
def api_promociones_items(promo_id):
    """Items dentro de una promocion.
    Passthrough de GET /seller-promotions/promotions/{promo_id}/items.
    ML exige ?promotion_type=... (ej: DEAL, PRICE_DISCOUNT, MARKETPLACE_CAMPAIGN, etc)."""
    try:
        if not request.args.get("promotion_type"):
            return jsonify({"error": "Falta query param 'promotion_type' (requerido por ML)"}), 400
        data, status = _ml_promos_get(f"/seller-promotions/promotions/{promo_id}/items")
        if status == 200:
            _persist_promo_items(promo_id, request.args.get("promotion_type"), data)
        return jsonify(data), status
    except Exception as e:
        print("❌ Error en /api/promociones/items:", e)
        return jsonify({"error": str(e)}), 500


def _ml_promos_write(method, resource, json_body=None, extra_params=None):
    """POST/DELETE a seller-promotions. SINGLE-SHOT: no reintenta (toca precios reales).
    Un 5xx/timeout en escritura es ambiguo (no sabes si ML lo aplico), por eso no hay retry.
    Respeta el throttle global de ML. Devuelve (payload, status_code)."""
    token = get_token()
    params = {k: v for k, v in request.args.items() if k != "app_version"}
    if extra_params:
        params.update(extra_params)
    params["app_version"] = "v2"
    _ml_wait_turn(f"https://api.mercadolibre.com{resource}", droppable=False)
    res = requests.request(
        method,
        f"https://api.mercadolibre.com{resource}",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        json=json_body,
        timeout=30,
    )
    if not res.content:
        # ML devuelve body vacio en DELETE (y algunos POST) exitosos.
        return {"ok": res.ok}, res.status_code
    try:
        return res.json(), res.status_code
    except Exception:
        return {"error": "respuesta no-JSON de ML", "raw": res.text}, res.status_code


def _promos_price_guard(body):
    """Devuelve lista de errores si detecta precios invalidos (<=0 o no numericos).
    Type-agnostic: solo chequea campos de precio presentes, no impone estructura de payload."""
    errs = []

    def _check(name, val):
        if val is None:
            return
        try:
            f = float(val)
        except (TypeError, ValueError):
            errs.append(f"{name} no es numerico: {val!r}")
            return
        if f <= 0:
            errs.append(f"{name} debe ser > 0 (recibido {f})")

    _check("deal_price", body.get("deal_price"))
    _check("top_deal_price", body.get("top_deal_price"))
    offers = body.get("offers")
    if isinstance(offers, list):
        for idx, off in enumerate(offers):
            if isinstance(off, dict):
                for k in ("new_price", "deal_price", "price"):
                    if k in off:
                        _check(f"offers[{idx}].{k}", off.get(k))
    return errs


@app.route("/api/promociones/item/<mla>", methods=["GET", "POST", "DELETE"])
def api_promociones_item(mla):
    """Promociones de un item puntual (Central de Promociones v2).
    GET    -> promos disponibles/activas para el item (lectura).
    POST   -> inscribe/actualiza el item en una promo (ESCRITURA: toca precio real).
    DELETE -> saca el item de una promo (ESCRITURA)."""
    if request.method == "GET":
        try:
            data, status = _ml_promos_get(f"/seller-promotions/items/{mla}")
            if status == 200:
                _persist_item_promos(mla, data)
            return jsonify(data), status
        except Exception as e:
            print("❌ Error en GET /api/promociones/item:", e)
            return jsonify({"error": str(e)}), 500

    # Kill-switch de ops para toda escritura (emergencia sin deploy).
    if os.getenv("PROMOS_WRITE_ENABLED", "1") != "1":
        return jsonify({"error": "Escritura de promociones deshabilitada (PROMOS_WRITE_ENABLED != 1)"}), 503

    if request.method == "POST":
        try:
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify({"error": "Body JSON requerido (objeto con promotion_id, promotion_type, deal_price/offers...)"}), 400
            if not body.get("promotion_type"):
                return jsonify({"error": "Falta 'promotion_type' en el body (requerido por ML)"}), 400
            price_errs = _promos_price_guard(body)
            if price_errs:
                return jsonify({"error": "Precios invalidos", "detalle": price_errs}), 400
            print(f"📝 PROMO WRITE POST mla={mla} type={body.get('promotion_type')} "
                  f"promo_id={body.get('promotion_id')} deal_price={body.get('deal_price')} "
                  f"top_deal_price={body.get('top_deal_price')}")
            data, status = _ml_promos_write("POST", f"/seller-promotions/items/{mla}", json_body=body)
            print(f"📝 PROMO WRITE POST mla={mla} -> {status}")
            return jsonify(data), status
        except Exception as e:
            print("❌ Error en POST /api/promociones/item:", e)
            return jsonify({"error": str(e)}), 500

    if request.method == "DELETE":
        try:
            if not request.args.get("promotion_type"):
                return jsonify({"error": "Falta query param 'promotion_type' (requerido por ML para DELETE)"}), 400
            print(f"🗑️ PROMO WRITE DELETE mla={mla} type={request.args.get('promotion_type')} "
                  f"promo_id={request.args.get('promotion_id')}")
            data, status = _ml_promos_write("DELETE", f"/seller-promotions/items/{mla}")
            print(f"🗑️ PROMO WRITE DELETE mla={mla} -> {status}")
            return jsonify(data), status
        except Exception as e:
            print("❌ Error en DELETE /api/promociones/item:", e)
            return jsonify({"error": str(e)}), 500


@app.route("/api/promociones/item/<mla>/refresh", methods=["POST"])
def api_promociones_refresh(mla):
    """Refresca ml_item_promotions para UN MLA on-demand (post aplicar/desaplicar).
    Reusa reconcile_item_promotions: GET live /seller-promotions/items/{mla} +
    upsert + close-set (baja candidate/started/pending ausentes a 'finished'). Idempotente."""
    try:
        reconcile_item_promotions.ultimo_error = None
        ok = reconcile_item_promotions(mla)
        if ok:
            return jsonify({"mla": mla, "refreshed": True}), 200

        detalle = getattr(reconcile_item_promotions, "ultimo_error", None) or {}
        ml_status = detalle.get("ml_status")
        cuerpo = {
            "mla": mla,
            "refreshed": False,
            "reason": detalle.get("reason", "no se pudo refrescar"),
            "ml_status": ml_status,
        }

        # Un 4xx de ML es una condicion del ITEM (por ejemplo, publicacion
        # cerrada): permanente, no se arregla reintentando, y el consumidor
        # tiene que poder decir por que. Devolverlo como 502 lo hacia
        # indistinguible de "el proxy se cayo" — y peor: Cloudflare reemplaza
        # el cuerpo de un 5xx del origen por su propia pagina, asi que este
        # JSON ni siquiera llegaba.
        if isinstance(ml_status, int) and 400 <= ml_status < 500:
            return jsonify(cuerpo), 409

        # Un 5xx si es infraestructura: ahi el 502 es honesto y el consumidor
        # hace bien en reintentar.
        return jsonify(cuerpo), 502
    except Exception as e:
        print("❌ Error en refresh /api/promociones/item:", e)
        return jsonify({"error": str(e)}), 500


# -------------------------------------------------------------
# PxQ / Precio por Cantidad (precios mayoristas)
# Proxy delgado para pricing-app. Sin logica de negocio: la validacion
# (max 5 tramos, cantidad minima, precios decrecientes) vive del otro lado.
# Docs: https://developers.mercadolibre.com.ar/es_ar/precio-por-cantidad
#
# Los timeouts son deliberadamente MENORES que los del cliente
# (lectura 10s / escritura 15s) para que este proxy devuelva un status real
# antes de que el cliente corte y clasifique la escritura como ambigua.
# -------------------------------------------------------------
PXQ_READ_TIMEOUT = 8
PXQ_WRITE_TIMEOUT = 12
PXQ_CURRENCY_ID = "ARS"
PXQ_CONTEXT_RESTRICTIONS = ["channel_marketplace", "user_type_business"]

# Sin este header, GET /items/{id}/prices responde 200 pero OMITE los nodos
# con conditions.min_purchase_unit: se ven el precio standard y las promos,
# y los tramos PxQ desaparecen. Un 200 incompleto es indistinguible de "no
# hay tramos", y sobre el POST -que reemplaza el array completo- eso borra
# los tramos vivos. No sacar.
PXQ_SHOW_ALL_PRICES_HEADER = {"show-all-prices": "true"}

# Valores del campo 'pxq_write' que el POST agrega a las respuestas QUE GENERA
# el proxy (ver el contrato completo en el docstring de api_pxq_item_post).
# Las respuestas reenviadas de ML NO lo llevan: la ausencia del campo es la
# senal de "no sabemos si se aplico".
PXQ_WRITE_NOT_ATTEMPTED = "not_attempted"
PXQ_WRITE_AMBIGUOUS = "ambiguous"


def _ml_pxq_throttle():
    """Respeta el throttle global de ML."""
    _ml_wait_turn("https://api.mercadolibre.com/prices", droppable=False)


def _ml_pxq_payload(res):
    if not res.content:
        return {"ok": res.ok}
    try:
        return res.json()
    except Exception:
        return {"error": "respuesta no-JSON de ML", "raw": res.text}


def _flatten_pxq_prices(data):
    """Aplana la respuesta de GET /items/{id}/prices a los tramos PxQ.
    Un tramo PxQ es toda entrada con conditions.min_purchase_unit.

    Devuelve None si la respuesta no tiene la forma esperada. Ese None NO es
    lo mismo que []: [] afirma "ML no tiene tramos", y esa afirmacion no la
    tenemos si no entendimos el cuerpo. El caller lo traduce a 502."""
    if not isinstance(data, dict) or not isinstance(data.get("prices"), list):
        return None
    prices = data["prices"]
    tramos = []
    for entry in prices:
        if not isinstance(entry, dict):
            continue
        conditions = entry.get("conditions") or {}
        min_unit = conditions.get("min_purchase_unit")
        if min_unit is None:
            continue
        tramos.append({
            "id": entry.get("id"),
            "quantity": min_unit,
            "amount": entry.get("amount"),
        })
    return tramos


def _pxq_preserved_nodes(item_id):
    """Ids de los nodos de precio que NO son tramos PxQ: el precio estandar de
    cada canal (marketplace, mshops) y las promociones vivas.

    Existe porque el POST /prices/standard/quantity REEMPLAZA el array completo
    y el GET de este proxy solo expone los tramos PxQ. El cliente nunca ve
    estos ids, nunca los manda, y sin reinyectarlos aca la primera escritura
    los borraria.

    Devuelve (ids, timeout). ids es None ante CUALQUIER fallo: status != 200,
    cuerpo sin 'prices' como lista, respuesta no-dict, timeout o excepcion.
    Ese None NO es lo mismo que []: [] afirma "no hay nodos ajenos", y esa
    afirmacion no la tenemos si la lectura fallo. El caller falla cerrado.
    timeout separa el caso de red lenta para que el caller lo mapee a 504."""
    try:
        _ml_pxq_throttle()
        res = requests.get(
            f"https://api.mercadolibre.com/items/{item_id}/prices",
            headers={
                "Authorization": f"Bearer {get_token()}",
                # Sin este header ML omite los nodos con min_purchase_unit y la
                # deduplicacion contra los tramos del cliente queda ciega.
                **PXQ_SHOW_ALL_PRICES_HEADER,
            },
            timeout=PXQ_READ_TIMEOUT,
        )
    except requests.Timeout:
        print(f"⏱️ PXQ PRESERVE timeout item={item_id}")
        return None, True
    except Exception as e:
        print(f"❌ PXQ PRESERVE error item={item_id}: {e}")
        return None, False

    if res.status_code != 200:
        print(f"❌ PXQ PRESERVE item={item_id} -> {res.status_code}")
        return None, False

    data = _ml_pxq_payload(res)
    if not isinstance(data, dict) or not isinstance(data.get("prices"), list):
        print(f"❌ PXQ PRESERVE item={item_id} 200 con forma inesperada: {res.text[:300]}")
        return None, False

    ids = []
    for entry in data["prices"]:
        if not isinstance(entry, dict):
            continue
        conditions = entry.get("conditions") or {}
        if conditions.get("min_purchase_unit") is not None:
            continue
        if entry.get("id") is None:
            continue
        ids.append(entry["id"])
    return ids, False


def _pxq_to_ml_prices(entries):
    """Traduce la forma simplificada del cliente a la forma nativa de ML.
      {"id": "2"}                      -> conservar el tramo tal cual
      {"quantity": 10, "amount": 2850} -> crear el tramo
    NO agrega, quita, ordena ni deduplica: el POST de ML reemplaza el array
    completo y el cliente ya calcula el array final.
    Devuelve (prices, errores)."""
    prices = []
    errors = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"prices[{idx}] debe ser un objeto")
            continue
        if entry.get("id") is not None:
            prices.append({"id": entry["id"]})
            continue
        if entry.get("quantity") is None or entry.get("amount") is None:
            errors.append(f"prices[{idx}] necesita 'id' o bien 'quantity' + 'amount'")
            continue
        prices.append({
            "amount": entry["amount"],
            "currency_id": PXQ_CURRENCY_ID,
            "conditions": {
                "context_restrictions": list(PXQ_CONTEXT_RESTRICTIONS),
                "min_purchase_unit": entry["quantity"],
            },
        })
    return prices, errors


@app.route("/api/pxq/item/<item_id>", methods=["GET"])
def api_pxq_item_get(item_id):
    """Tramos PxQ VIVOS de la publicacion, aplanados y como array pelado.
    Nunca se cachea: pricing-app la usa como lectura fresca justo antes de
    escribir para detectar cambios hechos por fuera."""
    try:
        _ml_pxq_throttle()
        res = requests.get(
            f"https://api.mercadolibre.com/items/{item_id}/prices",
            headers={
                "Authorization": f"Bearer {get_token()}",
                **PXQ_SHOW_ALL_PRICES_HEADER,
            },
            timeout=PXQ_READ_TIMEOUT,
        )
        payload = _ml_pxq_payload(res)
        if res.status_code != 200:
            return jsonify(payload), res.status_code
        tramos = _flatten_pxq_prices(payload)
        if tramos is None:
            print(f"❌ PXQ READ item={item_id} 200 con forma inesperada: {res.text[:300]}")
            return jsonify({"error": "respuesta de precios de ML con forma inesperada"}), 502
        print(f"🔎 PXQ READ item={item_id} -> {len(tramos)} tramos")
        response = jsonify(tramos)
        response.headers["Cache-Control"] = "no-store"
        return response, 200
    except requests.Timeout:
        print(f"⏱️ PXQ READ timeout item={item_id}")
        return jsonify({"error": "timeout leyendo precios en ML"}), 504
    except Exception as e:
        print("❌ Error en GET /api/pxq/item:", e)
        return jsonify({"error": str(e)}), 500


@app.route("/api/pxq/item/<item_id>", methods=["POST"])
def api_pxq_item_post(item_id):
    """Escribe los tramos PxQ. SINGLE-SHOT: no reintenta.
    El POST de ML REEMPLAZA el array completo (no es PATCH): todo id que no
    venga en el body se borra.

    Se manda lo recibido y traducido MAS los ids de los nodos ajenos a PxQ
    (precio estandar de cada canal y promociones vivas). Esa reinyeccion vive
    de este lado a proposito: el GET expone solo los tramos PxQ, asi que el
    cliente no puede conocer esos ids ni mandarlos, y sin agregarlos aca la
    primera escritura los borraria.

    FALLA CERRADO: si no se pueden leer los precios actuales no se escribe
    (502). Escribir sin saber que hay del otro lado es borrar, y el borrado
    del precio estandar no se puede deshacer con un reintento.

    El status code de ML se preserva tal cual: un 5xx convertido en 2xx haria
    que pricing-app registre una escritura que nunca ocurrio.

    ---------------------------------------------------------------------
    CONTRATO CON EL CONSUMIDOR: status code + campo 'pxq_write'
    ---------------------------------------------------------------------
    El status code SOLO es estructuralmente insuficiente para saber si la
    escritura ocurrio: el status de ML se reenvia tal cual, asi que un 502
    propio y un 502 de ML colisionan y ninguna tabla de codigos los separa.
    Por eso el proxy agrega en el cuerpo el campo 'pxq_write':

      "not_attempted" -> se sabe CON CERTEZA que no se escribio nada.
      "ambiguous"     -> pudo haberse aplicado.

    Solo lo llevan las respuestas que GENERA el proxy. La respuesta reenviada
    de ML NO lo lleva a proposito: no sabemos si se aplico, y mutar el cuerpo
    de ML puede romper al consumidor. La AUSENCIA del campo es la senal.

    Regla que le queda al consumidor:
      pxq_write == "not_attempted"  => no se escribio, reintentar es seguro.
      cualquier otra cosa non-2xx   => ambiguo (campo "ambiguous" o campo
                                       ausente), NO reintentar a ciegas.

    Esa regla falla del lado seguro por defecto: si un gateway intermedio
    reemplaza el cuerpo por una pagina de error, el campo desaparece y el
    consumidor cae en "ambiguo", que es la clasificacion conservadora.

    INVARIANTE: TODO fallo previo a la escritura devuelve 502, incluido el
    TIMEOUT de la lectura previa.

    Ese timeout devolvia 504 y se cambio a proposito. HTTP puro pide 504 para
    un timeout de upstream, y se sacrifica esa pureza a cambio del invariante:
    asi 504 significa SIEMPRE "ambiguo" -tanto el nuestro por timeout del POST
    como el que pueda reenviar ML-. Antes 504 tenia dos significados opuestos
    ("no se escribio" y "quizas se escribio") y el consumidor no podia
    distinguirlos. NO revertir este caso a 504 por prolijidad HTTP: rompe el
    invariante y devuelve la ambiguedad que este cambio elimino."""
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("prices"), list):
            # Validacion local: ni siquiera se toco la red. Certeza total.
            return jsonify({
                "error": "Body JSON requerido: {\"prices\": [...]}",
                "pxq_write": PXQ_WRITE_NOT_ATTEMPTED,
            }), 400
        prices, errors = _pxq_to_ml_prices(body["prices"])
        if errors:
            return jsonify({
                "error": "Payload PxQ invalido",
                "detalle": errors,
                "pxq_write": PXQ_WRITE_NOT_ATTEMPTED,
            }), 400

        tramos_cliente = len(prices)
        preservados, lectura_timeout = _pxq_preserved_nodes(item_id)
        if preservados is None:
            # Fallo PREVIO a la escritura, por cualquier causa (status de ML o
            # timeout): el POST todavia no salio, asi que la certeza es total.
            # Ambos casos comparten el 502 por el invariante "504 => ambiguo"
            # documentado arriba; el motivo real va en el mensaje.
            if lectura_timeout:
                print(f"⏱️ PXQ WRITE abortado item={item_id}: timeout leyendo precios actuales")
                motivo = "timeout leyendo los precios actuales en ML; no se escribio"
            else:
                print(f"❌ PXQ WRITE abortado item={item_id}: no se pudieron leer los precios actuales")
                motivo = ("no se pudieron leer los precios actuales en ML; "
                          "no se escribio para no borrar el precio estandar ni las promociones")
            return jsonify({"error": motivo, "pxq_write": PXQ_WRITE_NOT_ATTEMPTED}), 502

        # Los ids de ML llegan indistintamente como int o str: comparar como str.
        ya_enviados = {str(p["id"]) for p in prices if p.get("id") is not None}
        agregados = 0
        for node_id in preservados:
            if str(node_id) in ya_enviados:
                continue
            prices.append({"id": node_id})
            ya_enviados.add(str(node_id))
            agregados += 1

        print(f"📝 PXQ WRITE item={item_id} tramos={tramos_cliente} preservados={agregados}")
        _ml_pxq_throttle()
        res = requests.request(
            "POST",
            f"https://api.mercadolibre.com/items/{item_id}/prices/standard/quantity",
            headers={"Authorization": f"Bearer {get_token()}"},
            json={"prices": prices},
            timeout=PXQ_WRITE_TIMEOUT,
        )
        print(f"📝 PXQ WRITE item={item_id} -> {res.status_code}")
        # PASSTHROUGH PURO: aca NO se agrega 'pxq_write'. No sabemos si ML
        # aplico la escritura, y mutar el cuerpo de ML puede romper al
        # consumidor. La ausencia del campo ya significa "ambiguo". No agregar.
        return jsonify(_ml_pxq_payload(res)), res.status_code
    except requests.Timeout:
        print(f"⏱️ PXQ WRITE timeout item={item_id} (ambiguo: pudo haberse aplicado)")
        return jsonify({
            "error": "timeout escribiendo precios en ML (ambiguo)",
            "pxq_write": PXQ_WRITE_AMBIGUOUS,
        }), 504
    except Exception as e:
        # AMBIGUO A PROPOSITO, no es un descuido: este except cubre todo el
        # handler y puede dispararse ANTES o DESPUES del POST a ML. Sin poder
        # distinguirlo se falla del lado seguro; marcarlo "not_attempted"
        # invitaria al consumidor a reintentar una escritura ya aplicada.
        print("❌ Error en POST /api/pxq/item:", e)
        return jsonify({"error": str(e), "pxq_write": PXQ_WRITE_AMBIGUOUS}), 500


# -------------------------------------------------------------
# 🔹 Estado de una publicacion (pausar / activar)
# Mismo contrato que el POST de PxQ, con el campo 'status_write':
#   "not_attempted" -> con certeza no se escribio (reintentar es seguro).
#   "ambiguous"     -> pudo haberse aplicado (NO reintentar a ciegas).
# La respuesta reenviada de ML no lleva el campo: su ausencia es "no sabemos".
# Interruptor ITEM_STATUS_WRITE_ENABLED: prendido salvo que valga "0".
# -------------------------------------------------------------
ITEM_STATUS_WRITE_TIMEOUT = 12
ITEM_STATUS_VALUES = ("paused", "active")
ITEM_STATUS_WRITE_NOT_ATTEMPTED = "not_attempted"
ITEM_STATUS_WRITE_AMBIGUOUS = "ambiguous"
_MLA_ITEM_ID = re.compile(r"^MLA\d+$")


@app.route("/api/items/<item_id>/status", methods=["PUT"])
def api_item_status_put(item_id):
    """Pausa o activa una publicacion: PUT /items/{id} con {"status": ...}.
    SINGLE-SHOT: no reintenta. El status code de ML se preserva tal cual."""
    if os.getenv("ITEM_STATUS_WRITE_ENABLED", "1") == "0":
        return jsonify({
            "error": "Escritura de estado de publicaciones deshabilitada",
            "status_write": ITEM_STATUS_WRITE_NOT_ATTEMPTED,
        }), 503
    body = request.get_json(silent=True)
    status = body.get("status") if isinstance(body, dict) else None
    if not _MLA_ITEM_ID.match(item_id) or status not in ITEM_STATUS_VALUES:
        # Validacion local: ni siquiera se toco la red. Certeza total.
        return jsonify({
            "error": "Se requiere un MLA y un body {\"status\": \"paused\" | \"active\"}",
            "status_write": ITEM_STATUS_WRITE_NOT_ATTEMPTED,
        }), 400
    try:
        print(f"📝 ITEM STATUS item={item_id} -> {status}")
        _ml_pxq_throttle()
        res = requests.put(
            f"https://api.mercadolibre.com/items/{item_id}",
            headers={"Authorization": f"Bearer {get_token()}"},
            json={"status": status},
            timeout=ITEM_STATUS_WRITE_TIMEOUT,
        )
        print(f"📝 ITEM STATUS item={item_id} -> {res.status_code}")
        # PASSTHROUGH PURO: sin 'status_write' (ver el contrato arriba).
        return jsonify(_ml_pxq_payload(res)), res.status_code
    except requests.Timeout:
        print(f"⏱️ ITEM STATUS timeout item={item_id} (ambiguo: pudo haberse aplicado)")
        return jsonify({
            "error": "timeout cambiando el estado en ML (ambiguo)",
            "status_write": ITEM_STATUS_WRITE_AMBIGUOUS,
        }), 504
    except Exception as e:
        # Ambiguo a proposito: puede dispararse antes o despues del PUT a ML.
        print("❌ Error en PUT /api/items/status:", e)
        return jsonify({"error": str(e), "status_write": ITEM_STATUS_WRITE_AMBIGUOUS}), 500


# -------------------------------------------------------------
# 🔹 Datos y descripcion de una publicacion (boton "Actualizar en ML")
# Mismo contrato de certeza que el PUT de estado, con un campo propio por ruta:
#   'data_write'        en PUT /api/items/<id>/data
#   'description_write' en PUT /api/items/<id>/description
# El campo lo agrega SOLO el proxy, nunca se agrega a un cuerpo de ML:
#   "not_attempted" -> con certeza no se escribio (reintentar es seguro).
#   "ambiguous"     -> pudo haberse aplicado (NO reintentar a ciegas).
# La respuesta reenviada de ML no lleva el campo: su ausencia es "no sabemos".
# Interruptores ITEM_DATA_WRITE_ENABLED / ITEM_DESCRIPTION_WRITE_ENABLED:
# prendidos salvo que valgan "0".
# -------------------------------------------------------------
ITEM_DATA_WRITE_TIMEOUT = 12
ITEM_DESCRIPTION_WRITE_TIMEOUT = 12
ITEM_DATA_WRITE_NOT_ATTEMPTED = "not_attempted"
ITEM_DATA_WRITE_AMBIGUOUS = "ambiguous"
ITEM_DESCRIPTION_WRITE_NOT_ATTEMPTED = "not_attempted"
ITEM_DESCRIPTION_WRITE_AMBIGUOUS = "ambiguous"

# Las UNICAS claves que el proxy reenvia a ML en /data. Todo lo demas se
# descarta a proposito: el consumidor manda el subconjunto que cambio, y una
# clave de mas (price, status, available_quantity) seria una escritura que
# nadie pidio.
ITEM_DATA_ALLOWED_KEYS = ("title", "pictures", "attributes")


def _item_write_not_attempted(stamp, message, status):
    """Respuesta propia del proxy: ML todavia no vio nada, certeza total."""
    return jsonify({stamp: ITEM_DATA_WRITE_NOT_ATTEMPTED, "message": message}), status


def _item_write_token(stamp):
    """Token de ML o la respuesta 503 'not_attempted' ya armada.

    Separado del PUT a proposito: si no hay token, la escritura no salio y el
    consumidor puede reintentar sin riesgo de duplicarla.
    """
    try:
        token = get_token()
    except Exception as e:
        print(f"❌ ITEM WRITE sin token ({stamp}):", e)
        return None, _item_write_not_attempted(
            stamp, "no se pudo obtener el token de ML; no se escribio", 503)
    if not token:
        return None, _item_write_not_attempted(
            stamp, "no hay token de ML disponible; no se escribio", 503)
    return token, None


@app.route("/api/items/<item_id>/data", methods=["PUT"])
def api_item_data_put(item_id):
    """Actualiza titulo, fotos y/o atributos: PUT /items/{id}.
    SINGLE-SHOT: no reintenta. El status code de ML se preserva tal cual."""
    if os.getenv("ITEM_DATA_WRITE_ENABLED", "1") == "0":
        return _item_write_not_attempted(
            "data_write", "escritura de datos de publicaciones deshabilitada", 503)
    if not _MLA_ITEM_ID.match(item_id):
        return _item_write_not_attempted(
            "data_write", "el item debe ser un MLA, por ejemplo MLA123456789", 400)

    body = request.get_json(silent=True)
    payload = {}
    if isinstance(body, dict):
        payload = {k: body[k] for k in ITEM_DATA_ALLOWED_KEYS if k in body}
    if not payload:
        return _item_write_not_attempted(
            "data_write",
            "se requiere al menos una de las claves 'title', 'pictures' o 'attributes'",
            422)

    token, fallo = _item_write_token("data_write")
    if fallo is not None:
        return fallo
    try:
        print(f"📝 ITEM DATA item={item_id} claves={sorted(payload)}")
        _ml_pxq_throttle()
        res = requests.put(
            f"https://api.mercadolibre.com/items/{item_id}",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=ITEM_DATA_WRITE_TIMEOUT,
        )
        print(f"📝 ITEM DATA item={item_id} -> {res.status_code}")
        # PASSTHROUGH PURO: sin 'data_write' (ver el contrato arriba).
        return jsonify(_ml_pxq_payload(res)), res.status_code
    except requests.Timeout:
        print(f"⏱️ ITEM DATA timeout item={item_id} (ambiguo: pudo haberse aplicado)")
        return jsonify({
            "data_write": ITEM_DATA_WRITE_AMBIGUOUS,
            "message": "timeout escribiendo los datos en ML (ambiguo)",
        }), 504
    except Exception as e:
        # Ambiguo a proposito: el PUT ya salio y no sabemos si ML lo aplico.
        print("❌ Error en PUT /api/items/data:", e)
        return jsonify({
            "data_write": ITEM_DATA_WRITE_AMBIGUOUS,
            "message": f"error escribiendo los datos en ML (ambiguo): {e}",
        }), 502


@app.route("/api/items/<item_id>/description", methods=["PUT"])
def api_item_description_put(item_id):
    """Reemplaza la descripcion: PUT /items/{id}/description?api_version=2.
    SINGLE-SHOT: no reintenta. El status code de ML se preserva tal cual."""
    if os.getenv("ITEM_DESCRIPTION_WRITE_ENABLED", "1") == "0":
        return _item_write_not_attempted(
            "description_write", "escritura de descripciones deshabilitada", 503)
    if not _MLA_ITEM_ID.match(item_id):
        return _item_write_not_attempted(
            "description_write", "el item debe ser un MLA, por ejemplo MLA123456789", 400)

    body = request.get_json(silent=True)
    plain_text = body.get("plain_text") if isinstance(body, dict) else None
    # Un texto en blanco borraria la descripcion publicada: eso nunca es lo
    # que el consumidor quiso, asi que no sale de aca.
    if not isinstance(plain_text, str) or not plain_text.strip():
        return _item_write_not_attempted(
            "description_write",
            "se requiere un body {\"plain_text\": \"<texto no vacio>\"}",
            422)

    token, fallo = _item_write_token("description_write")
    if fallo is not None:
        return fallo
    try:
        print(f"📝 ITEM DESC item={item_id} largo={len(plain_text)}")
        _ml_pxq_throttle()
        res = requests.put(
            f"https://api.mercadolibre.com/items/{item_id}/description?api_version=2",
            headers={"Authorization": f"Bearer {token}"},
            json={"plain_text": plain_text},
            timeout=ITEM_DESCRIPTION_WRITE_TIMEOUT,
        )
        print(f"📝 ITEM DESC item={item_id} -> {res.status_code}")
        # PASSTHROUGH PURO: sin 'description_write' (ver el contrato arriba).
        return jsonify(_ml_pxq_payload(res)), res.status_code
    except requests.Timeout:
        print(f"⏱️ ITEM DESC timeout item={item_id} (ambiguo: pudo haberse aplicado)")
        return jsonify({
            "description_write": ITEM_DESCRIPTION_WRITE_AMBIGUOUS,
            "message": "timeout escribiendo la descripcion en ML (ambiguo)",
        }), 504
    except Exception as e:
        # Ambiguo a proposito: el PUT ya salio y no sabemos si ML lo aplico.
        print("❌ Error en PUT /api/items/description:", e)
        return jsonify({
            "description_write": ITEM_DESCRIPTION_WRITE_AMBIGUOUS,
            "message": f"error escribiendo la descripcion en ML (ambiguo): {e}",
        }), 502


@app.route("/debug/promos")
def debug_promos():
    """TEMPORARY — probe empirica read-only para Central de Promociones (v2).
    Sin escritura. Vuelca:
      - la lista de promos del vendedor (/seller-promotions/users/{seller_id})
      - si ?mla=MLA...  -> promos disponibles/activas de ese item
      - si ?promo_id=&promotion_type=  -> items dentro de esa promo
    Sirve para ver la estructura EXACTA que espera ML antes de escribir.
    Borrar una vez confirmado el contrato de payload."""
    try:
        token = get_token()

        def _probe(resource, extra=None):
            params = {"app_version": "v2"}
            if extra:
                params.update(extra)
            res = ml_api_get(
                f"https://api.mercadolibre.com{resource}",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
            try:
                return {"status": res.status_code, "data": res.json()}
            except Exception:
                return {"status": res.status_code, "raw": res.text}

        seller_id = _promos_seller_id()
        if seller_id is None:
            return jsonify({"error": "seller_id no disponible (ml_tokens.user_id fila id=1)"}), 500

        out = {"seller_id": seller_id}
        out["promotions"] = _probe(f"/seller-promotions/users/{seller_id}")

        mla = (request.args.get("mla") or "").strip()
        if mla:
            out["item"] = {"mla": mla, **_probe(f"/seller-promotions/items/{mla}")}

        promo_id = (request.args.get("promo_id") or "").strip()
        promotion_type = (request.args.get("promotion_type") or "").strip()
        if promo_id and promotion_type:
            out["promo_items"] = {
                "promo_id": promo_id,
                "promotion_type": promotion_type,
                **_probe(f"/seller-promotions/promotions/{promo_id}/items",
                         {"promotion_type": promotion_type}),
            }

        return jsonify(out)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# =============================================================
# PxQ shipping cost — costo del bulto de N unidades
# =============================================================
# Contrato con pricing-app:
#   GET /api/shipping/seller-cost?item_id=<MLA>&quantity=<N>&tier_price=<precio_unitario>
#   200 -> {"amount": <numero>} = costo TOTAL del bulto de N unidades que
#   absorbe el vendedor. Cualquier otra cosa es un fallo y el cliente muestra
#   "envio no disponible".
#
# REGLA DURA: nunca devolver 0 (ni ningun numero) como sustituto de un fallo.
# 0 es un costo valido; fabricarlo inventaria un markup. Se falla con status.
#
# Por que dos llamadas a ML:
#   1) forma por item_id: ML calcula el peso facturable UNITARIO. Ya factura
#      por max(peso real, volumetrico = volumen_cm3 / 4000); no lo recalculamos
#      nosotros, se lo preguntamos.
#   2) forma por dimensions: peso facturable * N, para el bulto apilado.
#
# Por que no se multiplica el costo unitario por N: el peso escala lineal, el
# COSTO no. Medido en gold_special: 1u=9860, 2u=11830, 5u=17830, 10u=33570.
# Lineal habria dado 98600 en 10u. Hay que preguntarle a ML por cada N.
SHIPPING_COST_TIMEOUT = 10

# dimensions=10x10x10 es A PROPOSITO: una caja chica hace que mande el peso
# que pasamos y no el volumetrico de una caja inventada. Con 30x30x30 el
# billable salta de 3230 a 6750 y el costo sale inflado.
SHIPPING_COST_PROBE_BOX = "10x10x10"


def _shipping_free_options(seller_id, params):
    """GET /users/{seller_id}/shipping_options/free. Devuelve (body, error).

    error es (payload, status) listo para jsonify, o None si salio bien."""
    url, reason = build_ml_api_url(f"/users/{seller_id}/shipping_options/free")
    if url is None:
        return None, ({"error": f"URL de ML invalida: {reason}"}, 500)
    try:
        _ml_pxq_throttle()
        res = requests.get(
            url,
            headers={"Authorization": f"Bearer {get_token()}"},
            params=params,
            timeout=SHIPPING_COST_TIMEOUT,
        )
    except requests.Timeout:
        return None, ({"error": "timeout consultando el costo de envio a ML"}, 504)
    except Exception as e:
        return None, ({"error": f"error consultando el costo de envio a ML: {e}"}, 502)

    if res.status_code != 200:
        return None, ({"error": "ML rechazo la consulta de costo de envio",
                       "ml_status": res.status_code}, 502)
    try:
        body = res.json()
    except Exception:
        return None, ({"error": "respuesta no-JSON de ML"}, 502)
    if not isinstance(body, dict):
        return None, ({"error": "respuesta de ML con forma inesperada"}, 502)
    return body, None


@app.route("/api/shipping/seller-cost", methods=["GET"])
def api_shipping_seller_cost():
    item_id = (request.args.get("item_id") or "").strip().upper()
    if not item_id.startswith("MLA") or not item_id[3:].isdigit():
        return jsonify({"error": "item_id debe ser un MLA valido"}), 400

    try:
        quantity = int(request.args.get("quantity", ""))
    except ValueError:
        return jsonify({"error": "quantity debe ser un entero"}), 400
    if quantity < 1:
        return jsonify({"error": "quantity debe ser >= 1"}), 400

    try:
        tier_price = float(request.args.get("tier_price", ""))
    except ValueError:
        return jsonify({"error": "tier_price debe ser un numero"}), 400
    # Sin item_price ML devuelve list_cost: 0. Un precio <= 0 nos dejaria
    # entregando ese 0 como si fuera un costo real.
    if not tier_price > 0:
        return jsonify({"error": "tier_price debe ser > 0"}), 400

    # --- item: seller_id y listing_type_id ---
    # Sin listing_type_id ML no aplica el descuento del vendedor.
    item_url, reason = build_ml_api_url(f"/items/{item_id}")
    if item_url is None:
        return jsonify({"error": f"item_id invalido: {reason}"}), 400
    try:
        _ml_pxq_throttle()
        item_res = requests.get(
            item_url,
            headers={"Authorization": f"Bearer {get_token()}"},
            params={"attributes": "id,seller_id,listing_type_id"},
            timeout=SHIPPING_COST_TIMEOUT,
        )
    except requests.Timeout:
        return jsonify({"error": "timeout leyendo la publicacion en ML"}), 504
    except Exception as e:
        return jsonify({"error": f"error leyendo la publicacion en ML: {e}"}), 502
    if item_res.status_code != 200:
        return jsonify({"error": "ML rechazo la lectura de la publicacion",
                        "ml_status": item_res.status_code}), 502
    try:
        item = item_res.json()
    except Exception:
        return jsonify({"error": "respuesta no-JSON de ML al leer la publicacion"}), 502

    seller_id = (item or {}).get("seller_id")
    listing_type_id = (item or {}).get("listing_type_id")
    if seller_id is None or not listing_type_id:
        return jsonify({"error": "la publicacion no expone seller_id/listing_type_id"}), 502

    # --- 1) peso facturable UNITARIO, calculado por ML ---
    unit_body, err = _shipping_free_options(seller_id, {"item_id": item_id, "verbose": "true"})
    if err:
        payload, status = err
        return jsonify(payload), status
    unit_cov = ((unit_body or {}).get("coverage") or {}).get("all_country") or {}
    unit_billable = unit_cov.get("billable_weight")
    if not isinstance(unit_billable, (int, float)) or unit_billable <= 0:
        return jsonify({"error": "ML no devolvio billable_weight para la publicacion"}), 502

    # --- 2) costo del bulto de N unidades ---
    # El peso facturable SI escala lineal al apilar.
    bulk_weight = int(round(unit_billable * quantity))
    bulk_body, err = _shipping_free_options(seller_id, {
        "dimensions": f"{SHIPPING_COST_PROBE_BOX},{bulk_weight}",
        "item_price": tier_price,
        "listing_type_id": listing_type_id,
        "mode": "me2",
        "condition": "new",
    })
    if err:
        payload, status = err
        return jsonify(payload), status

    cov = ((bulk_body or {}).get("coverage") or {}).get("all_country") or {}
    # list_cost YA viene con el descuento aplicado; discount.promoted_amount es
    # el precio previo. Volver a aplicar el rate sobre list_cost lo parte al medio.
    list_cost = cov.get("list_cost")
    if not isinstance(list_cost, (int, float)) or isinstance(list_cost, bool):
        return jsonify({"error": "ML no devolvio list_cost para el bulto"}), 502

    print(f"📦 SHIPPING COST item={item_id} q={quantity} tier={tier_price} "
          f"billable={bulk_weight}g -> {list_cost}")

    response = jsonify({
        "amount": list_cost,
        "item_id": item_id,
        "quantity": quantity,
        "tier_price": tier_price,
        "currency_id": cov.get("currency_id"),
        "unit_billable_weight": unit_billable,
        "billable_weight": bulk_weight,
        "listing_type_id": listing_type_id,
    })
    response.headers["Cache-Control"] = "no-store"
    return response, 200


# TEMPORARY — empirical probe for /users/{user_id}/shipping_options/free
# Remove once seller_shipping_costs schema is finalized.
@app.route("/debug/seller-shipping-cost")
def debug_seller_shipping_cost():
    try:
        # 1) seller_id desde ml_tokens.user_id (fila id=1)
        with db_cursor() as cur:
            cur.execute("SELECT user_id FROM ml_tokens WHERE id = 1")
            row = cur.fetchone()
        if not row or row[0] is None:
            return jsonify({"error": "ml_tokens.user_id no disponible (fila id=1)"}), 500
        seller_id = row[0]

        # 2) MLAs: explicit ?mla=... + autofill desde webhooks hasta 3
        target = 3
        raw_mla = (request.args.get("mla") or "").strip()
        explicit = [m.strip() for m in raw_mla.split(",") if m.strip()] if raw_mla else []
        mlas = list(dict.fromkeys(explicit))  # dedup preservando orden

        if len(mlas) < target:
            need = target - len(mlas)
            with db_cursor() as cur:
                cur.execute("""
                    SELECT DISTINCT ON (resource) resource
                    FROM webhooks
                    WHERE topic = 'items'
                      AND resource ~ '^/items/MLA[0-9]+$'
                    ORDER BY resource, received_at DESC
                """)
                rows = cur.fetchall()
            recent = [r[0].split("/")[2] for r in rows]
            for mla in recent:
                if mla in mlas:
                    continue
                mlas.append(mla)
                if len(mlas) >= target:
                    break

        if not mlas:
            return jsonify({"error": "no hay MLAs para probar (pasá ?mla=... o llená webhooks)"}), 400

        token = get_token()
        headers = {"Authorization": f"Bearer {token}"}

        results = []
        for mla in mlas:
            url = f"https://api.mercadolibre.com/users/{seller_id}/shipping_options/free"
            params = {"item_id": mla, "verbose": "true"}
            res = ml_api_get(url, headers=headers, params=params)

            entry = {
                "mla_id": mla,
                "request_url": f"{url}?item_id={mla}&verbose=true",
                "status_code": res.status_code,
                "response_headers": {
                    k: v for k, v in res.headers.items()
                    if k.lower() in ("content-type", "x-rate-limit-remaining", "x-rate-limit-reset", "retry-after")
                },
            }
            try:
                entry["body"] = res.json()
            except Exception:
                entry["body_text"] = res.text

            results.append(entry)
            print(f"🔍 /shipping_options/free MLA={mla} status={res.status_code}")

        return jsonify({
            "seller_id": seller_id,
            "mlas_probed": mlas,
            "results": results,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# Operational: trigger or inspect the seller shipping-cost sweep job.
#
# PENDIENTE DE COORDINACION — NO aplicado todavia (Fase 0 del plan):
#   - pasar el disparo a POST
#   - eliminar el parametro ?force=1
# Los dos cambios estan frenados porque hay un llamador real por GET:
# sweep_shipping_costs.py (http_get sobre /admin/sweep-shipping-costs, y
# --force -> ?force=1). Es el script cron-friendly del repo. Cambiar el metodo
# ahora lo rompe en silencio: urlopen recibiria 405 y el cron fallaria sin que
# nadie lo mire. Hay que migrar el script y el cron en el mismo movimiento.
#
# Mientras tanto sigue expuesto el DoS: un prefetch, un crawler o un preview de
# link dispara el sweep con un GET.
@app.route("/admin/sweep-shipping-costs")
def admin_sweep_shipping_costs():
    # status-only mode: ?status=1
    if request.args.get("status"):
        return jsonify(dict(_sweep_state))

    force = request.args.get("force") == "1"
    dry_run = request.args.get("dry_run") == "1"
    try:
        limit_raw = request.args.get("limit")
        limit = int(limit_raw) if limit_raw else None
    except ValueError:
        return jsonify({"error": "limit must be int"}), 400
    try:
        min_age_hours = int(request.args.get("min_age_hours", 0))
    except ValueError:
        return jsonify({"error": "min_age_hours must be int"}), 400

    with _sweep_lock:
        if _sweep_state["running"] and not force:
            return jsonify({"error": "sweep already running", "state": dict(_sweep_state)}), 409
        _sweep_state.update({
            "running": True,
            "started_at": datetime.now(ZoneInfo("UTC")).isoformat(),
            "finished_at": None,
            "processed": 0,
            "skipped": 0,
            "errors": 0,
            "total_enumerated": 0,
            "last_mla": None,
            "dry_run": dry_run,
            "limit": limit,
            "min_age_hours": min_age_hours,
            "stopped": None,
            "rate_limited": False,
        })

        # El thread se crea y arranca DENTRO del lock. Cuando estaba afuera, el
        # guard de "ya esta corriendo" no serializaba nada: dos requests
        # concurrentes pasaban el chequeo, la segunda pisaba _sweep_state y
        # arrancaban dos sweeps sobre el mismo vendedor.
        # _sweep_seller_shipping_costs no toma _sweep_lock, asi que no hay deadlock.
        t = threading.Thread(
            target=_sweep_seller_shipping_costs,
            args=(limit, dry_run, min_age_hours),
            daemon=True,
        )
        t.start()

    return jsonify({
        "status": "started",
        "dry_run": dry_run,
        "limit": limit,
        "min_age_hours": min_age_hours,
        "poll": "/admin/sweep-shipping-costs?status=1",
    }), 202


# =============================================================
# Barrido de tramos PxQ de todo el catalogo
# =============================================================
# Por que existe: pricing-app filtra la LISTA de productos por "tiene precios
# mayoristas". Hasta ahora los tramos solo se persistian cuando un humano
# entraba a un producto, asi que el filtro veia una fraccion del catalogo.
#
# Clonado de /admin/sweep-shipping-costs a proposito: mismos parametros
# (?status, ?force, ?dry_run, ?limit, ?min_age_hours), mismo estado en memoria,
# misma conexion dedicada, mismos flushes por lote.
#
# NO toca la escritura de precios PxQ: este barrido es solo lectura contra ML.
PXQ_SWEEP_BATCH = 50

_pxq_sweep_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "processed": 0,
    "skipped": 0,
    "errors": 0,
    "with_tiers": 0,
    "total_enumerated": 0,
    "last_mla": None,
    "dry_run": False,
    "limit": None,
    "min_age_hours": 0,
    "stopped": None,  # why it ended before the last MLA
}
_pxq_sweep_lock = threading.Lock()


def _enumerate_active_mlas(seller_id, headers, limit, log):
    """MLAs activos del vendedor via search_type=scan (aguanta >1000 items).
    Devuelve None si ML corta la enumeracion: None no es lo mismo que [], y []
    haria que el caller crea que el catalogo esta vacio."""
    all_mlas = []
    scroll_id = None
    url = f"https://api.mercadolibre.com/users/{seller_id}/items/search"
    while True:
        params = {"status": "active", "search_type": "scan", "limit": 100}
        if scroll_id:
            params["scroll_id"] = scroll_id
        res = ml_api_get(url, headers=headers, params=params)
        if res.status_code != 200:
            log(f"❌ pxq sweep: enumeracion status={res.status_code}, abort")
            return None
        data_page = res.json()
        page = data_page.get("results") or []
        for entry in page:
            mla = entry if isinstance(entry, str) else (entry or {}).get("id")
            if mla:
                all_mlas.append(mla)
        scroll_id = data_page.get("scroll_id")
        if not page or not scroll_id:
            break
        if limit and len(all_mlas) >= limit:
            all_mlas = all_mlas[:limit]
            break
    return all_mlas


def _pxq_tiers_for_item(item_id):
    """Tramos PxQ vivos de una publicacion, con su currency_id.

    Devuelve (tramos, error). tramos es None ante CUALQUIER fallo de lectura o
    forma inesperada: None NO es [], y [] afirma "esta publicacion no tiene
    tramos". Escribir esa afirmacion sin haberla leido borraria tramos reales."""
    try:
        _ml_pxq_throttle()
        res = requests.get(
            f"https://api.mercadolibre.com/items/{item_id}/prices",
            headers={
                "Authorization": f"Bearer {get_token()}",
                # Sin este header ML omite los nodos con min_purchase_unit, o sea
                # justo los tramos que venimos a buscar.
                **PXQ_SHOW_ALL_PRICES_HEADER,
            },
            timeout=PXQ_READ_TIMEOUT,
        )
    except requests.Timeout:
        return None, "timeout"
    except Exception as e:
        return None, str(e)

    if res.status_code != 200:
        return None, f"status={res.status_code}"

    data = _ml_pxq_payload(res)
    tramos = _flatten_pxq_prices(data)
    if tramos is None:
        return None, "forma inesperada"

    currency_by_id = {}
    for entry in (data.get("prices") or []):
        if isinstance(entry, dict):
            currency_by_id[entry.get("id")] = entry.get("currency_id")
    for t in tramos:
        t["currency_id"] = currency_by_id.get(t["id"])
    return tramos, None


def _flush_pxq_batch(conn, batch, log):
    """Reemplaza los tramos de las MLAs del lote y registra el scan.
    Devuelve True si commiteo."""
    if not batch:
        return True
    mlas = [mla for mla, _ in batch]
    rows = [
        (mla, t["quantity"], t["amount"], t.get("currency_id"), t.get("id"))
        for mla, tiers in batch for t in tiers
    ]
    scans = [(mla, len(tiers)) for mla, tiers in batch]
    try:
        with conn.cursor() as cur:
            # DELETE + INSERT y no UPSERT: un tramo que ML ya no tiene debe
            # desaparecer, y un UPSERT lo dejaria vivo para siempre.
            cur.execute("DELETE FROM ml_pxq_price_tiers WHERE mla = ANY(%s)", (mlas,))
            if rows:
                execute_values(cur, """
                    INSERT INTO ml_pxq_price_tiers
                        (mla, quantity, amount, currency_id, price_id, updated_at)
                    VALUES %s
                """, [(r[0], r[1], r[2], r[3], r[4], datetime.now(ZoneInfo("UTC"))) for r in rows])
            execute_values(cur, """
                INSERT INTO ml_pxq_tier_scans (mla, tier_count, source, fetched_at)
                VALUES %s
                ON CONFLICT (mla) DO UPDATE SET
                    tier_count = EXCLUDED.tier_count,
                    source = EXCLUDED.source,
                    fetched_at = EXCLUDED.fetched_at
            """, [(m, c, "sweep", datetime.now(ZoneInfo("UTC"))) for m, c in scans])
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        log(f"❌ pxq sweep: flush fallo ({e})")
        return False


def _sweep_pxq_tiers(limit, dry_run, min_age_hours):
    """Worker de /admin/sweep-pxq-tiers. Conexion dedicada + lotes, igual que el
    sweep de costos de envio, para no pelearle el pool a pricing-app."""
    import builtins, functools, sys
    log = functools.partial(builtins.print, file=sys.stderr, flush=True)
    conn = None
    try:
        with db_cursor() as cur:
            cur.execute("SELECT user_id FROM ml_tokens WHERE id = 1")
            row = cur.fetchone()
        if not row or row[0] is None:
            log("❌ pxq sweep: ml_tokens.user_id ausente")
            _pxq_sweep_state["errors"] += 1
            _pxq_sweep_state["stopped"] = "no seller id"
            return
        seller_id = row[0]

        admin_url = os.getenv("DATABASE_ADMIN_URL") or os.getenv("DATABASE_URL")
        conn = psycopg2.connect(admin_url)
        conn.autocommit = False

        headers = {"Authorization": f"Bearer {get_token()}"}
        all_mlas = _enumerate_active_mlas(seller_id, headers, limit, log)
        if all_mlas is None:
            _pxq_sweep_state["errors"] += 1
            _pxq_sweep_state["stopped"] = "the enumeration failed"
            return

        _pxq_sweep_state["total_enumerated"] = len(all_mlas)
        log(f"🔍 pxq sweep: {len(all_mlas)} MLAs activos (dry_run={dry_run}, min_age_hours={min_age_hours})")

        fresh_set = set()
        if min_age_hours > 0 and all_mlas:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT mla FROM ml_pxq_tier_scans "
                    "WHERE mla = ANY(%s) AND fetched_at > NOW() - (%s || ' hours')::interval",
                    (all_mlas, min_age_hours),
                )
                fresh_set = {r[0] for r in cur.fetchall()}
            conn.commit()
            _pxq_sweep_state["skipped"] = len(fresh_set)

        to_process = [m for m in all_mlas if m not in fresh_set]

        if dry_run:
            _pxq_sweep_state["processed"] = len(to_process)
            log(f"✅ pxq sweep dry_run: would process {len(to_process)}, skip {len(fresh_set)}")
            return

        batch = []
        for mla in to_process:
            _pxq_sweep_state["last_mla"] = mla
            tiers, err = _pxq_tiers_for_item(mla)
            if tiers is None:
                # Lectura fallida: no se escribe nada para esta MLA. Lo contrario
                # borraria tramos reales por un 500 de ML.
                log(f"⚠️ pxq sweep {mla}: {err}, skip")
                _pxq_sweep_state["errors"] += 1
                continue
            batch.append((mla, tiers))
            _pxq_sweep_state["processed"] += 1
            if tiers:
                _pxq_sweep_state["with_tiers"] += 1
            if len(batch) >= PXQ_SWEEP_BATCH:
                if not _flush_pxq_batch(conn, batch, log):
                    _pxq_sweep_state["errors"] += 1
                    _pxq_sweep_state["stopped"] = "a batch was not stored"
                    log("❌ pxq sweep: abort tras fallo de flush")
                    return
                batch = []

        if batch and not _flush_pxq_batch(conn, batch, log):
            _pxq_sweep_state["errors"] += 1
            _pxq_sweep_state["stopped"] = "a batch was not stored"
            return

        log(f"✅ pxq sweep done: processed={_pxq_sweep_state['processed']} "
            f"with_tiers={_pxq_sweep_state['with_tiers']} "
            f"skipped={_pxq_sweep_state['skipped']} errors={_pxq_sweep_state['errors']}")
    except Exception as e:
        log(f"❌ pxq sweep: {e}")
        _pxq_sweep_state["errors"] += 1
        _pxq_sweep_state["stopped"] = f"crash: {type(e).__name__}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _pxq_sweep_state["finished_at"] = datetime.now(ZoneInfo("UTC")).isoformat()
        _pxq_sweep_state["running"] = False


@app.route("/admin/sweep-pxq-tiers")
def admin_sweep_pxq_tiers():
    # status-only mode: ?status=1
    if request.args.get("status"):
        return jsonify(dict(_pxq_sweep_state))

    force = request.args.get("force") == "1"
    dry_run = request.args.get("dry_run") == "1"
    try:
        limit_raw = request.args.get("limit")
        limit = int(limit_raw) if limit_raw else None
    except ValueError:
        return jsonify({"error": "limit must be int"}), 400
    try:
        min_age_hours = int(request.args.get("min_age_hours", 0))
    except ValueError:
        return jsonify({"error": "min_age_hours must be int"}), 400

    with _pxq_sweep_lock:
        if _pxq_sweep_state["running"] and not force:
            return jsonify({"error": "sweep already running",
                            "state": dict(_pxq_sweep_state)}), 409
        _pxq_sweep_state.update({
            "running": True,
            "started_at": datetime.now(ZoneInfo("UTC")).isoformat(),
            "finished_at": None,
            "processed": 0,
            "skipped": 0,
            "errors": 0,
            "with_tiers": 0,
            "total_enumerated": 0,
            "last_mla": None,
            "dry_run": dry_run,
            "limit": limit,
            "min_age_hours": min_age_hours,
            "stopped": None,
        })
        # El thread arranca DENTRO del lock: afuera, dos requests concurrentes
        # pasaban el guard de "ya esta corriendo" y arrancaban dos sweeps.
        # _sweep_pxq_tiers no toma _pxq_sweep_lock, asi que no hay deadlock.
        threading.Thread(
            target=_sweep_pxq_tiers,
            args=(limit, dry_run, min_age_hours),
            daemon=True,
        ).start()

    return jsonify({
        "status": "started",
        "dry_run": dry_run,
        "limit": limit,
        "min_age_hours": min_age_hours,
        "poll": "/admin/sweep-pxq-tiers?status=1",
    }), 202


def save_token_to_db(token_data: dict):
    expires_in = int(token_data.get("expires_in", 0))  # <-- tiene que existir antes del execute

    with db_cursor() as cur:
        cur.execute("""
            UPDATE ml_tokens
               SET access_token = %s,
                   refresh_token = COALESCE(%s, refresh_token),
                   token_type = %s,
                   scope = %s,
                   user_id = %s,
                   expires_at = NOW() + (%s || ' seconds')::interval - interval '60 seconds',
                   updated_at = NOW()
             WHERE id = 1
        """, (
            token_data.get("access_token"),
            token_data.get("refresh_token"),
            token_data.get("token_type"),
            token_data.get("scope"),
            token_data.get("user_id"),
            expires_in,  # <-- ahora sí existe
        ))

def load_token_from_db():
    with db_cursor() as cur:
        cur.execute("""
            SELECT access_token, refresh_token, EXTRACT(EPOCH FROM expires_at) AS expires_epoch
            FROM ml_tokens
            WHERE id = 1
        """)
        row = cur.fetchone()
        if not row:
            return None
        access_token, refresh_token, expires_epoch = row
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_epoch": float(expires_epoch) if expires_epoch is not None else 0.0
        }

if __name__ == "__main__":
    port = int(os.getenv("PORT", 3000))
    app.run(host="0.0.0.0", port=port)


