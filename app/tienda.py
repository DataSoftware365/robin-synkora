"""La tienda en línea del negocio (WooCommerce), solo de consulta.

Lee el catálogo PÚBLICO (`/wp-json/wc/store/v1/products`): el mismo que ve
cualquiera en la página, sin llaves y sin poder cambiar nada.

Se baja completo y se busca aquí, no con el buscador de WooCommerce: el suyo
exige la frase literal y «filamento pla negro» devolvía cero productos en una
tienda con ocho.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("nea.tienda")

TTL_SEGUNDOS = 600.0
# Con la tienda caída se sigue sirviendo lo último que se leyó, pero no un
# precio de ayer: pasado este tope se dice que no se pudo consultar.
VENCIDO_SEGUNDOS = 3600.0
POR_PAGINA = 100
MAX_PAGINAS = 30
MAX_RESULTADOS = 6

SCHEMA_BUSCAR: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "buscar_producto",
        "description": (
            "Busca en la tienda en línea del negocio y devuelve productos con su "
            "precio, si hay existencias y su enlace, al momento. Llámala ANTES de "
            "hablar del precio, la disponibilidad o el enlace de cualquier "
            "producto, y cuando el lead pregunte si manejan algo o pida opciones."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "consulta": {
                    "type": "string",
                    "description": (
                        "Qué busca, en pocas palabras: tipo, material, color, "
                        "marca, modelo o medida. Ej.: «filamento PETG negro», "
                        "«boquilla 0.4 Ender 3», «impresora Bambu A1»."
                    ),
                },
                "precio_maximo": {
                    "type": "number",
                    "description": "Solo si el lead dio un tope de presupuesto.",
                },
                "mas_baratos_primero": {
                    "type": "boolean",
                    "description": "true si pide lo más barato o económico.",
                },
            },
            "required": ["consulta"],
        },
    },
}

_VACIAS = frozenset(
    "a al algo algun alguna con cual cuales cuanto cuesta de del disponible el en es "
    "esta estan hay la las lo los manejan me mi mas o para por precio que quiero "
    "se su tiene tienen un una unas unos venden vale valor y busco necesito 3d "
    "barata barato buena bueno economica economico empezar mejor".split()
)
# Cómo lo dice la gente → cómo lo llama la tienda.
_SINONIMOS = {
    "nozzle": "boquilla",
    "nozle": "boquilla",
    "nozel": "boquilla",
    "rollo": "filamento",
    "bobina": "filamento",
    "carrete": "filamento",
    "fan": "ventilador",
    "scanner": "escaner",
    "bambulab": "bambu",
    "gray": "gris",
    "black": "negro",
    "white": "blanco",
}


_PALABRA = re.compile(r"\d+(?:\.\d+)?[a-z]*|[a-z]+\d*[a-z0-9]*")
# Lo que sigue a «para» dice con qué sirve, no qué es: un filamento «para
# impresora 3D» no es una impresora.
_PARA_QUE = re.compile(r"\b(?:para|compatible)\b")


def _plano(texto: str) -> str:
    s = unicodedata.normalize("NFKD", html.unescape(texto or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    # «0,4 mm» y «0.4mm» son la misma medida.
    s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    return re.sub(r"(?<=\d)(?=(?:mm|cm|kg|gr|g|w|v|k)\b)", " ", s)


def _raiz(palabra: str) -> str:
    """Singular y masculino a lo bruto: «negras» y «negro» → «negr»."""
    p = _SINONIMOS.get(palabra, palabra)
    if len(p) > 3 and p.isalpha():
        if p.endswith("es") and p[-3] not in "aeiou":
            p = p[:-2]
        elif p.endswith("s"):
            p = p[:-1]
        p = _SINONIMOS.get(p, p)
        if len(p) > 3 and p[-1] in "aoe":
            p = p[:-1]
    return p


def _palabras(texto: str) -> list[str]:
    return [_raiz(p) for p in _PALABRA.findall(_plano(texto))]


def _con_pegadas(palabras: list[str]) -> frozenset[str]:
    """También de a dos sin espacio: «CR Touch» se busca como «crtouch»."""
    return frozenset(palabras) | {a + b for a, b in zip(palabras, palabras[1:])}


def _limpio(texto: str, tope: int) -> str:
    s = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", texto or "")).split())
    return s if len(s) <= tope else s[: tope - 1].rsplit(" ", 1)[0] + "…"


def _dinero(valor: float | None, moneda: str) -> str | None:
    if not valor:
        return None
    if moneda == "COP" or float(valor).is_integer():
        cifra = f"{valor:,.0f}"
    else:
        cifra = f"{valor:,.2f}"
    if moneda == "COP":
        cifra = cifra.replace(",", ".")
    return f"${cifra}" + ("" if moneda == "COP" else f" {moneda}")


@dataclass
class Producto:
    nombre: str
    enlace: str
    precio: float | None
    precio_normal: float | None
    moneda: str
    desde: bool
    hay: bool
    categorias: list[str]
    opciones: dict[str, list[str]]
    descripcion: str
    primera: str = ""
    en_nombre: frozenset[str] = field(default_factory=frozenset)
    en_uso: frozenset[str] = field(default_factory=frozenset)
    en_ficha: frozenset[str] = field(default_factory=frozenset)
    en_texto: frozenset[str] = field(default_factory=frozenset)

    def palabras(self) -> frozenset[str]:
        return self.en_nombre | self.en_uso | self.en_ficha | self.en_texto

    def peso(self, palabra: str) -> float:
        if palabra in self.en_nombre:
            return 3.0
        if palabra in self.en_ficha:
            return 2.0
        if palabra in self.en_uso:
            return 1.5
        return 1.0 if palabra in self.en_texto else 0.0


def _producto(p: dict[str, Any], host: str) -> Producto | None:
    nombre = _limpio(str(p.get("name") or ""), 160)
    enlace = str(p.get("permalink") or "")
    if not nombre or urlsplit(enlace).hostname != host:
        return None
    precios = p.get("prices") or {}
    escala = 10 ** int(precios.get("currency_minor_unit") or 0)

    def leer(valor: Any) -> float | None:
        try:
            return float(valor) / escala or None
        except (TypeError, ValueError):
            return None

    rango = precios.get("price_range") or None
    precio = leer(rango.get("min_amount")) if rango else leer(precios.get("price"))
    normal = leer(precios.get("regular_price"))
    categorias = [_limpio(str(c.get("name") or ""), 60) for c in p.get("categories") or []]
    opciones = {
        _limpio(str(a.get("name") or ""), 40): [
            _limpio(str(t.get("name") or ""), 40) for t in a.get("terms") or []
        ][:12]
        for a in p.get("attributes") or []
    }
    descripcion = _limpio(str(p.get("short_description") or ""), 260)
    es, uso = (_PARA_QUE.split(_plano(nombre), maxsplit=1) + [""])[:2]
    return Producto(
        nombre=nombre,
        enlace=enlace,
        precio=precio,
        precio_normal=normal if p.get("on_sale") and normal != precio else None,
        moneda=str(precios.get("currency_code") or ""),
        desde=bool(rango),
        hay=bool(p.get("is_in_stock")),
        categorias=categorias,
        opciones=opciones,
        descripcion=descripcion,
        primera=next(iter(_palabras(nombre)), ""),
        en_nombre=_con_pegadas(_palabras(es)),
        en_uso=_con_pegadas(_palabras(uso)),
        en_ficha=frozenset(
            _palabras(" ".join(categorias + [t for ts in opciones.values() for t in ts]))
        ),
        en_texto=_con_pegadas(_palabras(descripcion)),
    )


class TiendaNoDisponible(Exception):
    """No se pudo leer la tienda y lo último leído ya es viejo."""


class Tienda:
    def __init__(
        self, url: str, *, ttl: float = TTL_SEGUNDOS, client: httpx.AsyncClient | None = None
    ) -> None:
        self._url = url.rstrip("/")
        self._host = urlsplit(self._url).hostname or ""
        self._ttl = ttl
        self._client = client or httpx.AsyncClient(
            timeout=15.0, follow_redirects=True, headers={"User-Agent": "nea-agent"}
        )
        self._productos: list[Producto] = []
        self._leido_en: float | None = None
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def productos(self) -> list[Producto]:
        async with self._lock:
            edad = None if self._leido_en is None else time.monotonic() - self._leido_en
            if edad is not None and edad < self._ttl:
                return self._productos
            try:
                self._productos = await self._bajar()
                self._leido_en = time.monotonic()
            except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
                logger.warning("tienda: no pude leer el catálogo: %s", type(exc).__name__)
                if edad is None or edad >= VENCIDO_SEGUNDOS:
                    raise TiendaNoDisponible() from exc
            return self._productos

    async def _pagina(self, n: int) -> tuple[list[dict[str, Any]], int]:
        r = await self._client.get(
            f"{self._url}/wp-json/wc/store/v1/products",
            params={"per_page": POR_PAGINA, "page": n},
        )
        r.raise_for_status()
        cuerpo = r.json()
        if not isinstance(cuerpo, list):
            raise ValueError("el catálogo no es una lista")
        return cuerpo, int(r.headers.get("x-wp-totalpages") or 1)

    async def _bajar(self) -> list[Producto]:
        crudos, paginas = await self._pagina(1)
        for n in range(2, min(paginas, MAX_PAGINAS) + 1):
            crudos += (await self._pagina(n))[0]
        listos = [q for p in crudos if (q := _producto(p, self._host)) is not None]
        if not listos:
            raise ValueError("catálogo vacío")
        logger.info("tienda: %d productos leídos", len(listos))
        return listos

    async def buscar(
        self, consulta: str, precio_maximo: float | None = None, mas_baratos: bool = False
    ) -> dict[str, Any]:
        productos = await self.productos()
        pedidas = list(
            dict.fromkeys(_raiz(p) for p in _palabras_utiles(consulta))
        )
        if not pedidas:
            return {"ok": False, "error": "falta_consulta", "detalle": "di qué producto busca"}
        vocabulario = {w for p in productos for w in p.palabras()}
        pedidas = [_corregida(w, vocabulario) for w in pedidas]

        puntuados: list[tuple[int, float, Producto]] = []
        for p in productos:
            if precio_maximo and (p.precio is None or p.precio > precio_maximo):
                continue
            pesos = [p.peso(w) for w in pedidas]
            # Las que solo salen en la descripción no dicen qué es el producto.
            propias = sum(x > 1 for x in pesos)
            if propias * 2 >= len(pedidas):
                puntos = sum(pesos) + 1.5 * (p.primera in pedidas) - len(p.en_nombre) * 0.02
                puntuados.append((sum(x > 0 for x in pesos), puntos, p))
        completos = [x for x in puntuados if x[0] == len(pedidas)]
        exacta = bool(completos)
        if not exacta:
            # Nada cumple todo: lo más cercano, y se dice que es solo parecido.
            mejor = max((x[0] for x in puntuados), default=0)
            completos = [x for x in puntuados if x[0] == mejor and mejor * 2 >= len(pedidas)]
        # Lo que hay antes que lo agotado; dentro de eso, lo que mejor coincide.
        completos.sort(key=lambda x: (not x[2].hay, -x[1]))
        if mas_baratos and completos:
            # Por precio, pero entre los que SON lo que pidió: un repuesto
            # «para impresora» siempre ganaría a la impresora más barata.
            corte = max(x[1] for x in completos) - 1.0
            completos = [x for x in completos if x[1] >= corte and x[2].precio]
            completos.sort(key=lambda x: (not x[2].hay, x[2].precio))
        elegidos = [x[2] for x in completos[:MAX_RESULTADOS]]
        salida: dict[str, Any] = {
            "ok": True,
            "encontrados": len(completos),
            "coincidencia": "exacta" if exacta else "parecida" if elegidos else "ninguna",
            "productos": [_para_el_modelo(p) for p in elegidos],
        }
        # El modelo ve primero lo disponible: si lo que mejor coincide está
        # agotado, tiene que saberlo para no ofrecer otra cosa como si fuera eso.
        if completos:
            mejor_p = max(completos, key=lambda x: x[1])[2]
            if not mejor_p.hay and mejor_p not in elegidos:
                salida["mas_parecido_pero_agotado"] = _para_el_modelo(mejor_p)
        salida["nota"] = _NOTAS[salida["coincidencia"]]
        return salida


_NOTAS = {
    "exacta": "Usa el precio y el enlace tal cual. Muestra máximo 3 y di si alguno está agotado.",
    "parecida": (
        "Ninguno cumple todo lo que pidió. Dilo claro antes de ofrecer estos como "
        "alternativa, o prueba otra búsqueda con otras palabras."
    ),
    "ninguna": (
        "La búsqueda no encontró nada. No afirmes que el negocio no lo vende: prueba "
        "otra vez con menos palabras y, si tampoco, ofrece que un asesor lo confirme."
    ),
}


def _palabras_utiles(consulta: str) -> list[str]:
    crudas = _PALABRA.findall(_plano(consulta)[:200])
    # «Ender 3 V3 SE»: ahí «se» es el modelo.
    return [
        w
        for i, w in enumerate(crudas)
        if w not in _VACIAS or (w == "se" and i > 0 and crudas[i - 1][-1].isdigit())
    ][:10]


def _a_un_error(a: str, b: str) -> bool:
    """¿Las separa una letra de más, de menos, cambiada, o dos volteadas?"""
    if abs(len(a) - len(b)) > 1:
        return False
    i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return (
        a[i + 1 :] == b[i + 1 :]
        or a[i:] == b[i + 1 :]
        or a[i + 1 :] == b[i:]
        or (a[i : i + 2] == b[i : i + 2][::-1] and a[i + 2 :] == b[i + 2 :])
    )


def _corregida(palabra: str, vocabulario: set[str]) -> str:
    """Un error de dedo («filamneto») se lleva a la palabra que sí existe."""
    if palabra in vocabulario or len(palabra) < 5 or not palabra.isalpha():
        return palabra
    return next((w for w in sorted(vocabulario) if _a_un_error(palabra, w)), palabra)


def _para_el_modelo(p: Producto) -> dict[str, Any]:
    precio = _dinero(p.precio, p.moneda)
    datos: dict[str, Any] = {
        "nombre": p.nombre,
        "precio": (f"desde {precio}" if p.desde else precio) if precio else "sin precio publicado",
        "existencias": "disponible" if p.hay else "agotado",
        "enlace": p.enlace,
        "categorias": p.categorias,
        "descripcion": p.descripcion,
    }
    if p.precio_normal:
        datos["precio_antes_de_la_oferta"] = _dinero(p.precio_normal, p.moneda)
    if p.opciones:
        datos["opciones"] = p.opciones
    return datos
