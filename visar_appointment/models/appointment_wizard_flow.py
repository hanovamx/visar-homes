# -*- coding: utf-8 -*-
"""El flujo del wizard de reserva, sin HTTP.

Hasta ahora estas reglas —qué se invalida al cambiar un paso, qué paso viene
después, qué opciones son válidas y cómo se normaliza una respuesta— vivían en
el controlador web (`controllers/appointment.py`), atadas a `request.session`.

El agente de WhatsApp conduce **el mismo cuestionario** por RPC. Sin bajarlas
aquí tendría que reimplementarlas, y serían tres copias de la misma regla
divergiendo en cuanto alguien tocara una. Es el riesgo estructural del diseño 33
§11 ("dos front-ends, un flujo"), y ya se manifestó una vez: el web cobra 2,400
donde la cotización dice 1,900 (I-11).

**El estado entra y sale por parámetro.** `booking` es el mismo dict que el
controlador guardaba en la sesión:

    {'mode': 'wizard', 'master_appointment_type_id': int,
     'selections': {...}, 'zone_id': int, 'items': [...],
     'delivery_address': {...}, 'extras_accepted': [...]}

El controlador lo persiste en la sesión HTTP; el runtime de WhatsApp lo persiste
en su conversación. Ninguno de los dos decide nada: preguntan.

Tres cosas que NO son evidentes:

* **No se expone la tabla de dependencias, se expone la operación.**
  `_VISAR_CLEARS_TIERS` añade una regla de prefijo (`tier_*`) que no está en el
  dict; publicar el dict obligaría a reimplementar esa regla del otro lado, que
  es justo la divergencia que esto viene a cerrar.
* **La secuencia también es regla de negocio.** Saber que "plagas" va después de
  "motivo", y que un corte a valoración se salta las mediciones, es tan
  duplicable como los precios.
* **La normalización de la respuesta también.** "Protección general" activa las
  tres categorías; "termitas" corta a valoración. Si el runtime arma
  `selections` por su cuenta, esas reglas se pierden.
"""
import re
import unicodedata

from odoo import _, api, models
from odoo.tools import format_amount

# El agente de WhatsApp ya sabe donde esta la plaga (21-oct-2026): en vez de
# "¿Dónde fumigamos?" ofrece la otra zona. Textos de Ajustes → Visar (los campos
# viven en visar_whatsapp_agent); vacios, estos.
# El CP fuera de cobertura, dicho por WhatsApp (21-oct-2026): Visar pidio un
# mensaje mas amable y preguntar por otra direccion. Solo el agente: la web
# sigue con el suyo. Texto de Ajustes → Visar; vacio, este.
SIN_COBERTURA_PARAM = 'visar.cobertura.sin_servicio'
SIN_COBERTURA_DEFAULT = ("Lo siento, por el momento no damos servicio en el "
                         "código postal {cp}.")
OTRA_DIRECCION_PARAM = 'visar.cobertura.otra_direccion'
OTRA_DIRECCION_DEFAULT = "¿Tienes alguna otra dirección?"

COBERTURA_OFERTA_PARAM = 'visar.cobertura.oferta_%s'
COBERTURA_OFERTA_DEFAULT = {
    'interior': "Entonces fumigamos el interior. ¿Quieres fumigar también el "
                "exterior? Te lo recomendamos para que no vuelvan a entrar.",
    'exterior': "Entonces fumigamos el exterior. ¿Quieres fumigar también el "
                "interior? Te lo recomendamos para acabar con la plaga por "
                "completo.",
}

# Grupos de claves de selección por área del wizard.
_VISAR_INTERIOR_KEYS = ('interior_niveles', 'interior_estimado_m2', 'interior_proxy')
_VISAR_EXTERIOR_KEYS = ('exterior_band_id', 'exterior_rodea')
# El acuse del aviso de valoración. Separado de las claves del corte porque no se
# limpia en los mismos sitios: donde muere el corte muere el acuse (va dentro de
# `_VISAR_CUT_KEYS`), pero además hay pasos que NO tumban el corte y sí tienen que
# volver a avisar — cambiar de tramo puede meter un corte por área nuevo.
_VISAR_ACK_KEYS = ('valuation_ack',)
_VISAR_CUT_KEYS = ('requiere_valoracion', 'motivo_valoracion') + _VISAR_ACK_KEYS
_VISAR_PLAGA_KEYS = (
    'servicio_plaga', 'roedores', 'upsell_cebaderos', 'upsell_tapon',
    'upsell_guardapolvo') + _VISAR_CUT_KEYS

# Al (re)enviar un paso, se limpian estas claves de selección (dependencias que quedan
# inválidas si esa respuesta cambia). Además, los pasos en _VISAR_CLEARS_TIERS limpian
# todos los tramos elegidos (tier_*). Solo se limpia lo realmente dependiente: cambiar
# interior NO invalida exterior (mediciones independientes).
# La póliza y los extras se cotizan sobre los items resueltos: cualquier paso que
# los cambie invalida lo elegido, o se cobraría el precio de otra configuración.
#
# `extras_ids` NO es lo que se compra —eso es `booking['extras_accepted']`— sino
# la marca de "este paso ya se contestó". Sin ella, "no quiero ningún extra" y
# "todavía no le he preguntado" son el mismo estado (una lista vacía), y al
# corregir cualquier cosa se le volvía a preguntar.
_VISAR_POLIZA_KEYS = ('poliza_plan_id', 'extras_ids')
_VISAR_STEP_CLEARS = {
    'services': ('motivo',) + _VISAR_PLAGA_KEYS + ('cobertura',)
                + _VISAR_INTERIOR_KEYS + _VISAR_EXTERIOR_KEYS + _VISAR_POLIZA_KEYS,
    'motivo': _VISAR_PLAGA_KEYS,
    'plagas': _VISAR_PLAGA_KEYS + _VISAR_POLIZA_KEYS,
    'cobertura': _VISAR_INTERIOR_KEYS + _VISAR_EXTERIOR_KEYS + _VISAR_CUT_KEYS
                 + _VISAR_POLIZA_KEYS,
    'group': _VISAR_INTERIOR_KEYS + _VISAR_EXTERIOR_KEYS + _VISAR_CUT_KEYS
             + _VISAR_POLIZA_KEYS,
    # Interior y dimensiones NO limpian el corte por calificación —cambiar unos
    # metros no desdice que el cliente reportó termitas— pero SI el acuse: un
    # tramo nuevo puede meter un corte por área (`is_valuation`), y el aviso de
    # ese corte todavía no se ha dado.
    'interior': _VISAR_INTERIOR_KEYS + _VISAR_ACK_KEYS + _VISAR_POLIZA_KEYS,
    'exterior': _VISAR_EXTERIOR_KEYS + _VISAR_CUT_KEYS + _VISAR_POLIZA_KEYS,
    'dimensiones': _VISAR_ACK_KEYS + _VISAR_POLIZA_KEYS,
}
_VISAR_CLEARS_TIERS = ('services', 'cobertura', 'group')

# Paréntesis final del nombre de un tramo ("… (valoración técnica)"). Se recorta
# para la etiqueta del chat y se reemplaza por un subtítulo escrito aquí.
_VISAR_TRAILING_PAREN = re.compile(r'\s*\([^()]*\)\s*$')

# Las plagas que SÍ se atienden con el tabulador ya no están aquí: son el
# catálogo `visar.plaga` (Citas → Configuración → Plagas).

# Opciones que cortan a valoración, y con qué motivo. Solo en la rama correctiva:
# en preventivo el cliente no está reportando una plaga, está contratando protección.
VISAR_PLAGA_CUTS = (
    ('termitas', 'termitas'),
    ('chinches', 'chinches'),
    ('no_se', 'plaga_no_identificada'),
)

# La valoración que el cliente pide POR SU NOMBRE. No es un corte: nadie midió ni
# calificó nada, él llegó diciendo "quiero una valoración técnica". Hasta el
# 8-oct-2026 el cuestionario no tenía por dónde entrar con eso y le contestaba
# "¿Qué servicio necesitas? Fumigación / Áreas verdes" a quien ya lo había dicho.
# Es una fila más del primer paso: el `value` que publica, y el motivo que deja.
#
# Desde el 9-oct-2026 la fila se CONTESTA pero no se DICE (`oculta`): Visar pidió
# que la valoración no se ofrezca como un servicio más. Se propone cuando hace
# falta —los cortes de siempre, o el agente en la ruta de Información— y quien la
# acepta ahí o la pide por su nombre sigue entrando por esta fila.
VISAR_SERVICIO_VALORACION = 'valoracion'
VISAR_MOTIVO_VALORACION_PEDIDA = 'solicitada'

# La tercera opción del primer paso (9-oct-2026): fumigación y corte de áreas
# verdes juntos. No es un grupo ni un producto: es un ATAJO que elige los dos
# grupos de una vez, y de ahí el cuestionario sigue igual que si el cliente
# hubiera dicho "fumigación y jardín". El descuento de combo lo sigue decidiendo
# `visar.combo.rule` sobre lo que termine en la canasta; esta fila no promete
# ninguno. Los grupos van por `code`, que es lo que sobrevive entre bases.
VISAR_SERVICIO_COMBO = 'combo'
VISAR_COMBO_GRUPOS = ('fumigacion', 'corte')

# Cómo se elige el combo CONTESTANDO la pregunta, y solo así. "Los dos" es la
# respuesta natural a una lista cuya tercera fila son las otras dos juntas, pero
# suelta en la conversación anterior quiere decir otra cosa —casi siempre
# interior y exterior—, y el autopiloto, que relee esas frases, le colaría un
# servicio a quien no lo pidió. El runtime las lee de `keywords_directas`, que el
# autopiloto no mira. Las que valen en cualquier contexto ("combo", "paquete")
# son vocabulario normal: `_VISAR_GRUPO_KEYWORDS['combo']`.
_VISAR_COMBO_KEYWORDS_DIRECTAS = [
    'los dos', 'las dos', 'los 2', 'las 2', 'ambos', 'ambas', 'dos cosas',
]

# Cómo se le nombra al cliente el motivo del corte, en el aviso de valoración.
# Sin `_()` a nivel de módulo por lo mismo que `_VISAR_STEP_LABELS`: se evaluaría
# al importar, con el idioma equivocado. Encajan en "Para ___ necesitamos…".
_VISAR_VALUATION_REASONS = {
    'termitas': "atender termitas",
    'chinches': "atender chinches de cama",
    'plaga_no_identificada': "identificar qué plaga es",
    'area_excede_limite': "un área de ese tamaño",
}

# El vocabulario del CLIENTE para decir DONDE. Vive aqui, y no dentro del paso
# `cobertura` donde nacio, porque lo leen dos sitios que tienen que decir lo
# mismo: el paso que pregunta dónde fumigamos, y los pasos que MIDEN.
#
# Los que miden lo usan para otra cosa: para saber a qué lugar se refiere una
# medida suelta. El agente de WhatsApp llega al paso de los metros con varias
# frases que el cliente ya dijo -"como 190 metros", "el patio son 27 metros"- y
# sin este vocabulario las dos valen igual para los dos pasos: se contradicen,
# el autopiloto se para y el cliente vuelve a contestar lo que ya había dicho.
# Ver `lugares` / `mide_lugar` en `_visar_wizard_step_options`.
#
# Es copy de negocio: lo edita un consultor y no lleva `_()` a propósito, porque
# son las palabras que escribe el cliente, no texto que se le muestre.
_VISAR_LUGARES_KEYWORDS = {
    'interior': ['adentro', 'dentro', 'por dentro', 'la casa', 'solo la casa',
                 'construccion', 'construidos', 'construida'],
    'exterior': ['afuera', 'fuera', 'por fuera', 'patio', 'jardin',
                 'solo el patio', 'cochera', 'terraza'],
    'ambos': ['ambo', 'amba', 'las dos', 'los dos', 'las 2', 'los 2',
              'dos cosas', 'todo', 'completo', 'interior y exterior',
              'exterior e interior', 'adentro y afuera', 'dentro y fuera',
              'por dentro y por fuera', 'casa y patio', 'casa y jardin'],
}

# El vocabulario del CLIENTE para pedir cada servicio, por `code` de grupo.
#
# Nadie escribe "Fumigación" ni "Mantenimiento de áreas verdes": escribe el
# bicho que tiene o lo que ve en el jardín. Sin esto, el primer paso del
# cuestionario -"¿Qué servicio necesitas?"- no se podía dar por contestado con
# lo que el cliente ya había dicho, y como es el PRIMERO, se llevaba por delante
# todo lo que venía detrás.
#
# Pasó el 8-sep-2026: alguien escribió "tengo termitas", el agente le explicó
# bien la valoración técnica, pasó a agendar con `ya_dicho=['tengo termitas']`…
# y lo primero que le preguntó fue qué servicio quería.
#
# Es copy de negocio: lo edita un consultor cuando el chat le enseñe una palabra
# que no está. La clave es el `code` del grupo, no su id, para que sobreviva a
# una base distinta.
_VISAR_GRUPO_KEYWORDS = {
    'fumigacion': [
        'fumig', 'plaga', 'insecto', 'bicho', 'desinfect',
        # los bichos, con la raíz más corta que cubre sus variantes
        'cucarach', 'cuca', 'alacran', 'escorpion', 'hormig', 'arana',
        'araña', 'mosca', 'mosquit', 'zancud', 'rata', 'raton', 'roedor',
        'termit', 'chinch', 'pulga', 'garrapat', 'grillo', 'ciempies',
    ],
    # No es un grupo de servicio: es la fila "Visita de valoración técnica" del
    # primer paso (`VISAR_SERVICIO_VALORACION`). Vive aquí para que un consultor
    # le añada palabras desde Odoo igual que a las otras dos.
    'valoracion': [
        'valoracion', 'valorar', 'diagnostico', 'inspeccion', 'evaluacion',
        'revision tecnica', 'visita tecnica', 'que vengan a revisar',
        'que vengan a ver',
    ],
    'corte': [
        'jardin', 'jardiner', 'pasto', 'cesped', 'podar', 'poda', 'cortar',
        'corte', 'arbol', 'arbust', 'maleza', 'hierba', 'area verde',
        'areas verdes', 'yarda',
    ],
    # Tampoco es un grupo: es la fila del combo (`VISAR_SERVICIO_COMBO`). Solo
    # palabras que lo nombren en CUALQUIER contexto; "los dos" y compañía van
    # aparte, en `_VISAR_COMBO_KEYWORDS_DIRECTAS`, y ahí se explica por qué.
    'combo': [
        'combo', 'paquete', 'los dos servicios', 'ambos servicios',
        'los 2 servicios',
    ],
}

# Lo que ve un paso que MIDE: solo interior y exterior son lugares que se miden
# por separado, "ambos" no es un sitio al que se le tomen metros.
_VISAR_LUGARES_QUE_MIDEN = {
    clave: _VISAR_LUGARES_KEYWORDS[clave] for clave in ('interior', 'exterior')
}


# El vocabulario del CLIENTE para decir POR QUE llama. Nadie escribe
# "Correctivo": escribe que tiene alacranes en la cocina, y eso YA es la
# respuesta. Vivia incrustado en el paso `motivo`; sale aqui por lo mismo que
# `_VISAR_LUGARES_KEYWORDS`, para que haya UNA lista por opcion y
# `visar.agent.vocabulario` pueda ampliarla desde Odoo sin desplegar.
#
# Ojo al ampliar: el puntaje CUENTA keywords (`classify._scores`), asi que dos
# raices anidadas de la misma opcion suman dos puntos por un solo dato. "tengo"
# ya cubre "ya tengo".
#
# ⚠️ NOMBRAR UNA PLAGA YA ES CORRECTIVO. Nadie previene las termitas que acaba
# de ver: si el cliente dice cual es, la tiene. Sin esto, *"creo que son
# termitas"* no contestaba este paso —ningun verbo de posesion— y se le
# preguntaba "¿preventivo o correctivo?" a quien acababa de decir que bicho
# tiene. Peor en la rama de valoracion, donde la pregunta ademas no cambia nada.
# Y NO SABER cual es tambien es correctivo, por lo mismo: quien no identifica el
# bicho es porque lo esta viendo.
#
# No lleva 'plaga' a secas a proposito: chocaria con el 'no tengo plaga' de
# preventivo y empataria, y un empate aqui es volver a preguntar.
_VISAR_MOTIVO_KEYWORDS = {
    'preventivo': ['prevenir', 'preventiva', 'evitar',
                   'que no aparezcan', 'que no entren',
                   'que no lleguen', 'por si acaso',
                   'no tengo plaga', 'no he visto',
                   'antes de que', 'mantenimiento'],
    'correctivo': ['correctiva', 'tengo', 'tenemos', 'hay',
                   'salieron', 'aparecieron', 'he visto',
                   'hemos visto', 'se metieron', 'invadido',
                   'infestacion', 'estan saliendo',
                   'me estan', 'nos estan',
                   # los bichos, con la raíz más corta que cubre
                   # sus variantes y sin anidar (ver el aviso de
                   # `classify`)
                   'cucarach', 'cuca', 'alacran', 'hormig',
                   'arana', 'araña', 'mosca', 'mosquit',
                   'zancud', 'rata', 'raton', 'roedor',
                   'termit', 'chinch', 'pulga', 'garrapat',
                   'bicho', 'insecto',
                   # y las formas de decir "no sé cuál es"
                   'no se que', 'no se cual', 'no identifico',
                   'no sabria decir', 'algo esta'],
}

# El vocabulario de las plagas. Solo `no_se` trae palabras: es la fila que abre
# la visita de valoracion y nadie contesta "no estoy seguro" —dice "no se que
# es" o "algo hay"—, asi que sin ellas la opcion solo se elegia escribiendo casi
# su etiqueta y el cliente se quedaba repitiendo el paso.
#
# Las demas figuran vacias A PROPOSITO: la ranura tiene que existir para que un
# consultor pueda llenarla desde Odoo el dia que el chat le ensene una palabra.
_VISAR_PLAGAS_KEYWORDS = {
    'rastreros': [],
    'voladores': [],
    'roedores': [],
    'proteccion_general': [],
    'termitas': [],
    'chinches': [],
    'no_se': ['no se', 'no lo se', 'no se que',
              'no se cual', 'ni idea', 'no identifico',
              'no sabria', 'no lo he visto bien',
              'no distingo', 'algo hay', 'algo esta',
              'no estoy segur'],
}

# La salida explicita de los dos pasos opcionales. En el chat un menu sin fila de
# rechazo es una pregunta sin respuesta valida: quien no queria nada se quedaba
# en bucle o compraba el add-on para poder avanzar.
_VISAR_EXTRAS_KEYWORDS = {
    'no_gracias': ['no gracias', 'ninguno', 'ninguna', 'nada',
                   'asi esta bien', 'asi la dejo', 'nel'],
}

# ⚠️ "Solo este servicio" CONTRATABA una poliza (10-sep-2026). A "¿Te interesa
# contratarlo como poliza?" el cliente contesto eso, y se eligio *"3 servicios:
# Servicio plaga recurrente"*: la raiz "servic" del nombre del plan puntua en la
# fila de etiquetas, y la de "No, gracias" solo la tenia su DESCRIPCION
# ("Contrato solo este servicio"), que es la segunda fila y nunca llego a
# leerse. El cliente lo cazo en el resumen; si no, se le cobraba una suscripcion.
#
# Las FRASES de varias palabras son las que lo arreglan, no las sueltas: en un
# paso de una sola respuesta `flow._frase_unica` las lee ANTES que el conteo de
# raices, y ahi "solo este servicio" ya no compite con el "servicio" del plan.
# Nombrar un plan ("la anual", "la de 3 servicios") lo sigue eligiendo.
#
# ⚠️ Y desde el 11-sep-2026 la fila se LLAMA *"Un solo servicio"*, asi que su
# propia etiqueta entra en esta lista. No es redundante: contestar copiando lo
# que se ve en pantalla es la forma mas natural de contestar, y medido contra el
# catalogo real *"un solo servicio"* elegia el plan *"3 servicios"* -la misma
# raiz "servic", el mismo incidente de arriba-. Si alguien renombra la fila,
# aqui hay que poner el nombre nuevo.
_VISAR_POLIZA_KEYWORDS = {
    'no_gracias': [
        'no gracias', 'ninguna', 'ninguno', 'nel',
        'solo este servicio', 'solo este', 'solo el servicio',
        'solo quiero este', 'solo quiero el servicio', 'nada mas este',
        'nomas este', 'solo esta vez', 'una sola vez', 'de contado',
        'sin poliza', 'sin suscripcion', 'no quiero poliza',
        'no quiero suscripcion', 'no quiero la poliza',
        'no quiero la suscripcion',
        # La etiqueta de la propia fila, y como la escribe la gente.
        'un solo servicio', 'solo un servicio', 'un servicio unico',
        'solo uno', 'pago unico',
    ],
}

# El acuse del aviso de valoracion. Es un paso de UNA sola opcion, asi que el
# autopiloto nunca lo contesta solo (ver `agent._autopiloto`); las palabras son
# para quien escribe "va" o "adelante" a mano.
_VISAR_VALUATION_KEYWORDS = {
    'continuar': [],
}

# Las RANURAS de vocabulario: que opciones del cuestionario admiten palabras del
# cliente, y que trae el codigo de fabrica en cada una.
#
# Es la tabla que `visar.agent.vocabulario` valida y amplia. Anadir una ranura
# nueva son dos cosas: una entrada aqui, y usar `_visar_vocabulario` en el paso
# que la publica. Si falta la segunda, las palabras se guardan y no se aplican
# nunca —el peor final posible, porque parece que funciona.
#
# La clave de cada opcion es la que el paso usa para BUSCAR su vocabulario, que
# no siempre es el `value` que publica: en `services` es el `code` del grupo (su
# id cambia entre bases) y en `extras`/`poliza` es 'no_gracias' (su value es 0).
_VISAR_VOCABULARIO_BASE = {
    'services': _VISAR_GRUPO_KEYWORDS,
    'motivo': _VISAR_MOTIVO_KEYWORDS,
    'plagas': _VISAR_PLAGAS_KEYWORDS,
    'cobertura': _VISAR_LUGARES_KEYWORDS,
    'valuation': _VISAR_VALUATION_KEYWORDS,
    'extras': _VISAR_EXTRAS_KEYWORDS,
    'poliza': _VISAR_POLIZA_KEYWORDS,
}

def visar_nombre_completo(nombre):
    """¿Es un nombre COMPLETO? Nombre y al menos un apellido.

    Visar, 19-oct-2026: el agente pide siempre el nombre completo, para no
    tener dos fichas «Ana» que nadie distingue. Dos palabras con al menos dos
    letras cada una: «Ana Ruiz» sí, «Ana» no, «Ana R.» no.
    """
    palabras = [p for p in (nombre or '').split()
                if sum(ch.isalpha() for ch in p) >= 2]
    return len(palabras) >= 2


def _visar_vocab_norm(palabra):
    """Minusculas y sin acentos, como el `normalize.norm` del runtime.

    Solo se usa para COMPARAR: lo que se publica es la palabra tal cual la
    escribio quien la escribio. Hace falta porque el puntaje cuenta keywords
    (`classify._scores`) y el runtime compara ya normalizado: "araña" y "arana"
    son la misma pista, y colarla dos veces valdria dos puntos por un solo dato.
    """
    limpio = unicodedata.normalize('NFD', (palabra or '').strip().lower())
    return ''.join(c for c in limpio if unicodedata.category(c) != 'Mn')


# Claves de paso que el flujo puede devolver como "el siguiente".
VISAR_STEP_SERVICES = 'services'
VISAR_STEP_VALUATION = 'valuation'
VISAR_STEP_ADDRESS = 'address'
VISAR_STEP_NAME = 'nombre'
VISAR_STEP_EXTRAS = 'extras'
VISAR_STEP_POLIZA = 'poliza'
VISAR_STEP_SCHEDULE = 'schedule'

# Valor de la opcion "no quiero poliza". Cero porque no puede ser el id de ningun
# plan, y porque `_visar_wizard_id_list` ya lo descarta: la respuesta acaba en
# `poliza_plan_id = False`, exactamente igual que si el cliente no eligiera nada.
VISAR_POLIZA_NONE = 0
# Misma idea para los extras. El paso es OPCIONAL y se cierra vacio, pero en el
# chat un menu sin fila de rechazo es una pregunta sin respuesta valida: mientras
# hubo boton, el "Listo, Enviar" hacia de salida; sin el, quien no queria nada se
# quedaba en bucle o compraba el add-on para poder avanzar. El id 0 no existe en
# `product.product`, asi que el filtro de ofertas lo descarta solo.
VISAR_EXTRAS_NONE = 0

# Periodicidad en espanol, por (unidad, singular/plural). El campo nativo
# `billing_period_display_sentence` NO sirve para el chat: su fuente es inglesa
# ("per month") y se traduce con el idioma del USUARIO RPC, que es en_US. Aqui no
# se depende de traducciones para un texto que ve el cliente.
# Etiquetas CORTAS de cada paso, para el menú de "quiero cambiar algo". No sirve
# el título del paso: son preguntas ("¿Qué servicio necesitas?") y una fila de
# WhatsApp son 24 caracteres. Sin `_()` por lo mismo que las de abajo.
_VISAR_STEP_LABELS = {
    'services': "Servicio",
    'motivo': "Preventivo o correctivo",
    'plagas': "Plagas",
    'cobertura': "Interior o exterior",
    'interior': "Medidas de interior",
    'exterior': "Medidas de exterior",
    'dimensiones': "Medidas",
    'address': "Dirección",
    'nombre': "Nombre",
    'extras': "Extras",
    'poliza': "Suscripción",
}

# Sin `_()`: a nivel de modulo se evaluaria una sola vez, al importar, con el
# idioma que hubiera entonces. Son literales en el idioma en el que se habla con
# el cliente, que es el mismo en los dos canales.
_VISAR_PERIOD_LABELS = {
    'week': ("a la semana", "cada %s semanas"),
    'month': ("al mes", "cada %s meses"),
    'year': ("al año", "cada %s años"),
}

# CUANTOS periodos, no cada cuanto: "3 meses" para el primer cobro adelantado.
# `_VISAR_PERIOD_LABELS` no sirve para esto -dice periodicidad, no cantidad- y
# escribir "cubre cada 3 meses" en la pantalla de pago no significa nada.
_VISAR_PERIOD_NOUNS = {
    'day': ("día", "días"),
    'week': ("semana", "semanas"),
    'month': ("mes", "meses"),
    'year': ("año", "años"),
}


class AppointmentType(models.Model):
    _inherit = 'appointment.type'

    # ------------------------------------------------------------------
    # Estado: podar y fusionar
    # ------------------------------------------------------------------

    @api.model
    def _visar_wizard_clear_downstream(self, selections, step_key):
        """Selecciones que sobreviven al (re)enviar `step_key`.

        La regla de los tramos va por PREFIJO (`tier_*`) y no está en
        `_VISAR_STEP_CLEARS`: por eso lo que se publica hacia fuera es esta
        operación y no la tabla.
        """
        norm = 'group' if step_key.startswith('group_') else step_key
        keys = set(_VISAR_STEP_CLEARS.get(norm, ()))
        clears_tiers = norm in _VISAR_CLEARS_TIERS
        result = {}
        for key, value in (selections or {}).items():
            if key in keys:
                continue
            if clears_tiers and key.startswith('tier_'):
                continue
            result[key] = value
        return result

    @api.model
    def _visar_wizard_commit(self, booking, step_key, updates):
        """Aplica la respuesta de un paso y devuelve un booking NUEVO.

        Puro: no toca sesión ni base. El llamador decide dónde persistirlo.
        """
        booking = dict(booking or {})
        if not booking.get('mode'):
            master = self._visar_get_master_appointment_type()
            booking['mode'] = 'wizard'
            booking['master_appointment_type_id'] = master.id if master else False
        selections = self._visar_wizard_clear_downstream(
            booking.get('selections') or {}, step_key)
        selections.update(updates or {})
        booking['selections'] = selections
        return booking

    # ------------------------------------------------------------------
    # Lecturas del catálogo que el flujo necesita
    # ------------------------------------------------------------------

    @api.model
    def _visar_wizard_groups(self):
        """Grupos de servicio ofrecibles en el paso 1."""
        return self.env['visar.service.group'].sudo().search([
            ('active', '=', True),
            ('show_in_wizard', '=', True),
        ])

    @api.model
    def _visar_wizard_combo_groups(self):
        """Los grupos que junta la fila del combo, o ninguno si falta alguno.

        Ver `VISAR_SERVICIO_COMBO`. Vacío = la fila no se publica y contestarla
        no elige nada.
        """
        grupos = self._visar_wizard_groups().filtered(
            lambda g: g.code in VISAR_COMBO_GRUPOS)
        if set(grupos.mapped('code')) != set(VISAR_COMBO_GRUPOS):
            return grupos.browse()
        return grupos

    @api.model
    def _visar_wizard_selected_groups(self, selections):
        Group = self.env['visar.service.group'].sudo()
        return Group.browse((selections or {}).get('group_ids') or []).exists()

    @api.model
    def _visar_wizard_fumigacion_selected(self, selections):
        """True si entre los grupos elegidos está fumigación (dispara motivo/plagas/cobertura)."""
        return any(g.code == 'fumigacion'
                   for g in self._visar_wizard_selected_groups(selections))

    @api.model
    def _visar_wizard_coverage_group(self):
        """Grupo cuyas dimensiones se eligen por el paso de cobertura."""
        return self.env['visar.service.group'].sudo().search(
            [('code', '=', 'fumigacion')], limit=1)

    @api.model
    def _visar_wizard_fum_dimensions_for_coverage(self, coverage):
        """Dimensiones de fumigación que corresponden a la cobertura elegida."""
        group = self._visar_wizard_coverage_group()
        if not group:
            return self.env['visar.service.dimension']
        dims = group.dimension_ids.filtered('active')
        interior = dims.filtered(lambda d: d.measure_type == 'interior')
        exterior = dims.filtered(lambda d: d.measure_type == 'exterior')
        if coverage == 'interior':
            return interior
        if coverage == 'exterior':
            return exterior
        return interior | exterior

    @api.model
    def _visar_wizard_group_needs_substep(self, group):
        """True si el grupo tiene más de una dimensión activa y hay que preguntar cuál."""
        return len(group.dimension_ids.filtered('active')) > 1

    @api.model
    def _visar_wizard_next_group_substep(self, selections):
        """Primer grupo elegido que aún no tiene dimensiones.

        Excluye fumigación: sus dimensiones salen del paso de cobertura.
        """
        selections = selections or {}
        coverage_group = self._visar_wizard_coverage_group()
        dimension_ids = set(selections.get('dimension_ids') or [])
        for group in self._visar_wizard_selected_groups(selections).sorted('sequence'):
            if group == coverage_group:
                continue
            if not self._visar_wizard_group_needs_substep(group):
                continue
            group_dim_ids = set(group.dimension_ids.filtered('active').ids)
            if not group_dim_ids.intersection(dimension_ids):
                return group
        return self.env['visar.service.group']

    @api.model
    def _visar_wizard_auto_dimensions(self, groups, dimension_ids):
        """Añade las dimensiones de grupos que solo tienen una (no hay qué preguntar)."""
        result = set(dimension_ids or [])
        for group in groups:
            dims = group.dimension_ids.filtered('active')
            if len(dims) == 1:
                result.add(dims.id)
        return list(result)

    @api.model
    def _visar_wizard_dim_has_tier(self, selections, dimension):
        """True si la dimensión ya tiene tramo elegido."""
        selections = selections or {}
        key = dimension._visar_tier_field_name()
        return bool(selections.get(key)
                    or (selections.get('tiers') or {}).get(str(dimension.id)))

    @api.model
    def _visar_wizard_dims_by_measure(self, selections, measure_type):
        return self._visar_selection_dimension_ids(selections).filtered(
            lambda d: d.measure_type == measure_type)

    @api.model
    def _visar_wizard_tier_for_m2(self, dimension, m2):
        """Tramo cuyo rango contiene `m2` para esa dimensión (o vacío)."""
        template = self.env['product.template'].sudo(
        )._visar_get_service_template_for_dimension(dimension)
        if not template:
            return self.env['visar.service.tier']
        return template._visar_tier_for_dimension_m2(dimension, m2)

    @api.model
    def _visar_wizard_requires_valuation(self, selections):
        """True si el cuestionario cortó a visita de valoración."""
        selections = selections or {}
        # Corte por calificación (termitas/chinches/plaga no identificada).
        if selections.get('requiere_valoracion'):
            return True
        # Corte por tramo (área fuera del tabulador).
        return any(item.get('is_valuation')
                   for item in self._visar_resolve_wizard_items(selections))

    @api.model
    def _visar_wizard_valuation_inline(self, booking):
        """¿Este canal pregunta el aviso de valoración EN LÍNEA, o corta ahí?

        Quién lo sabe es el canal, no el flujo — igual que `needs_name`. El web
        tiene a dónde cortar: una página de aviso propia (`/wizard/valoracion-aviso`)
        y un flujo de valoración con su propia URL. El chat no tiene páginas: si el
        cuestionario se para, la conversación se para, y eso es exactamente el fallo
        que describe I-17.

        El web NUNCA pone la bandera, así que para él este paso sigue siendo
        terminal y su recorrido no cambia ni un byte.
        """
        return bool((booking or {}).get('valuation_inline'))

    @api.model
    def _visar_wizard_valuation_ack(self, booking):
        """True si el cliente ya acusó el aviso (precio + motivo)."""
        selections = (booking or {}).get('selections') or {}
        return bool(selections.get('valuation_ack'))

    @api.model
    def _visar_wizard_valuation_items(self):
        """El único `item` de una visita de valoración: precio fijo, sin medidas.

        `_visar_resolve_wizard_items` no sirve aquí y no es un descuido suyo: solo
        emite items para dimensiones con un tramo elegido (`tier_*`), y el corte por
        calificación —termitas, chinches, "no sé qué es"— **nunca elige tramo**. El
        corte existe justamente para no medir.

        Sin esto, el paso de la dirección devuelve `no_items` y la rama sigue sin
        cerrar aunque la secuencia ya llegue hasta él.

        Es la misma lista que `_agent_booking_context` armaba a mano en el módulo
        del agente. Vive aquí para que resumen, extras, cotización y horarios lean
        todos de un solo sitio.
        """
        template = self.env['product.template'].sudo()._visar_get_valuation_template()
        apt_type = self._visar_get_valuation_appointment_type()
        if not template or not apt_type:
            return []
        variant = template.product_variant_id
        if not variant:
            return []
        return [{
            'dimension_id': False,
            'tier_id': False,
            'variant_id': variant.id,
            'product_id': variant.id,
            'product_tmpl_id': template.id,
            'appointment_type_id': apt_type.id,
            'is_valuation': True,
            'quantity': 1,
        }]

    @api.model
    def _visar_wizard_dimension_sections(self, selections, measure_type='direct'):
        """Secciones de tramos por dimensión, para los pasos de medición."""
        ProductTemplate = self.env['product.template'].sudo()
        sections = []
        for dimension in self._visar_wizard_dims_by_measure(selections, measure_type):
            template = ProductTemplate._visar_get_service_template_for_dimension(dimension)
            if not template:
                continue
            sections.append({
                'dimension': dimension,
                'dimension_id': dimension.id,
                'label': dimension._visar_wizard_label(),
                'field_name': dimension._visar_tier_field_name(),
                'tiers': template._visar_tiers_for_dimension(dimension),
            })
        return sections

    # ------------------------------------------------------------------
    # Secuencia
    # ------------------------------------------------------------------

    @api.model
    def _visar_wizard_next_step(self, booking):
        """Clave del siguiente paso PENDIENTE, hasta la dirección.

        Reproduce exactamente el orden del web. Termina en `address` a
        propósito: extras y póliza solo se pueden decidir con zona e items
        resueltos, y eso pasa AL enviar la dirección
        (ver `_visar_wizard_next_after_address`).
        """
        selections = (booking or {}).get('selections') or {}
        # La valoración pedida por su nombre contesta el primer paso SIN elegir
        # grupo: no hay grupo que elegir, lo que se vende es la visita. El web
        # nunca llega aquí con ese estado, así que su orden no cambia.
        if (not selections.get('group_ids')
                and not selections.get('requiere_valoracion')):
            return VISAR_STEP_SERVICES

        inline = self._visar_wizard_valuation_inline(booking)
        acked = self._visar_wizard_valuation_ack(booking)

        # Corte a valoración: atajo global para no re-preguntar mediciones cuando
        # ya se decidió que va valoración. En el chat el aviso es un paso más y,
        # una vez acusado, se sigue a la dirección (el técnico va a ir igual). En
        # el web sigue siendo terminal: allí se corta a un flujo propio.
        if selections.get('requiere_valoracion'):
            if not (inline and acked):
                return VISAR_STEP_VALUATION
            # Acusado: se salta el resto del cuestionario —no hay nada que medir—
            # y se va derecho a la dirección.
            return VISAR_STEP_ADDRESS

        if self._visar_wizard_fumigacion_selected(selections):
            if not selections.get('motivo'):
                return 'motivo'
            if not selections.get('servicio_plaga'):
                return 'plagas'
            if not selections.get('cobertura'):
                return 'cobertura'

        next_group = self._visar_wizard_next_group_substep(selections)
        if next_group:
            return 'group_%s' % next_group.id

        dims = self._visar_selection_dimension_ids(selections)

        def needs(measure_type):
            return any(d.measure_type == measure_type
                       and not self._visar_wizard_dim_has_tier(selections, d)
                       for d in dims)

        if needs('interior'):
            return 'interior'
        if needs('exterior'):
            return 'exterior'
        if needs('direct'):
            return 'dimensiones'

        # Corte por tramo (área fuera del tabulador): mismo trato que el de
        # calificación, pero aquí las mediciones ya se contestaron.
        if self._visar_wizard_requires_valuation(selections) and not (inline and acked):
            return VISAR_STEP_VALUATION
        return VISAR_STEP_ADDRESS

    @api.model
    def _visar_wizard_needs_name(self, booking):
        """¿Hay que preguntar el nombre del cliente?

        Solo cuando **el llamador dice que no sabe quién es** (`needs_name`) y el
        cliente no lo ha dado ya. Quién lo sabe es el canal, no el flujo: por
        WhatsApp la identidad es el teléfono —y si no hay `res.partner` con ese
        número, no hay nombre— mientras que el wizard web lo recoge en el
        formulario nativo del final. El web nunca pone la bandera, así que para
        él este paso no existe.
        """
        booking = booking or {}
        if not booking.get('needs_name'):
            return False
        return not ((booking.get('selections') or {}).get('nombre') or '').strip()

    @api.model
    def _visar_wizard_step_after(self, booking, step=VISAR_STEP_ADDRESS):
        """Siguiente paso del tramo POSTERIOR a la dirección.

        Es una cadena lineal —dirección → nombre → extras → póliza → horario—
        donde cada eslabón puede no existir. Se recorre desde el paso que se acaba
        de contestar, y no desde el principio: extras y póliza se preguntan UNA
        vez, y contestarlos no hace desaparecer la oferta (los add-ons se siguen
        ofreciendo aunque el cliente ya haya dicho que no). Arrancar siempre desde
        el principio devolvería al cliente al paso que acaba de contestar.

        El nombre sigue en esta cadena por quien la recorre desde la dirección,
        pero el cuestionario del chat lo pregunta ANTES de la dirección
        (`_visar_wizard_next_pending_step`).
        """
        chain = [VISAR_STEP_NAME, VISAR_STEP_EXTRAS, VISAR_STEP_POLIZA,
                 VISAR_STEP_SCHEDULE]
        start = chain.index(step) + 1 if step in chain else 0
        for candidate in chain[start:]:
            if candidate == VISAR_STEP_NAME and not self._visar_wizard_needs_name(booking):
                continue
            if candidate == VISAR_STEP_EXTRAS and not self._visar_wizard_extras_offers(booking):
                continue
            if candidate == VISAR_STEP_POLIZA and not self._visar_wizard_poliza_context(booking):
                continue
            return candidate
        return VISAR_STEP_SCHEDULE

    @api.model
    def _visar_wizard_next_pending_step(self, booking):
        """El primer paso SIN CONTESTAR de todo el cuestionario, tramo final incluido.

        `_visar_wizard_next_step` solo cubre hasta la dirección, y
        `_visar_wizard_step_after` es otra cosa: "sigue la cadena desde el paso que
        acabas de contestar". Las dos sirven para avanzar hacia adelante, y ninguna
        contesta la pregunta que hace falta al **corregir**: *¿queda algo por
        preguntar?*

        Sin ella, corregir un paso volvía a recorrer la cadena entera desde el
        principio y le preguntaba otra vez los extras y la póliza aunque no
        dependieran de lo que había cambiado. La regla que se quiere es la del
        cliente: **cambia lo que tocaste, vuelve a preguntar solo lo que dependía
        de ello, y para lo demás enséñame el resumen.** Eso ya lo consigue la poda
        (`_visar_wizard_clear_downstream`): lo que dependía perdió su respuesta y
        aquí aparece como pendiente; lo que no, conserva la suya y se salta.

        Cómo se sabe que un paso del tramo final está contestado:

        | Paso | Marca |
        |---|---|
        | `nombre` | `selections['nombre']` |
        | `extras` | la CLAVE `extras_ids` existe (aunque esté vacía) |
        | `poliza` | la CLAVE `poliza_plan_id` existe (aunque sea `False`) |

        Es la presencia de la clave, no su valor: "dije que no" y "no me lo has
        preguntado" tienen que ser estados distintos, y la poda borra la clave
        justo cuando la respuesta deja de valer.
        """
        booking = booking or {}
        step = self._visar_wizard_next_step(booking)
        if step != VISAR_STEP_ADDRESS:
            return step
        # El nombre va ANTES de la dirección (14-oct-2026): con los dos, el
        # agente guarda la dirección en la ficha del cliente en ese momento y no
        # al final, y quien deja la reserva a medias no tiene que repetirla.
        if self._visar_wizard_needs_name(booking):
            return VISAR_STEP_NAME
        # La dirección es el paso que resuelve zona e items: sin ellos resueltos,
        # sigue pendiente por mucho que haya un texto guardado.
        if not (booking.get('delivery_address') and booking.get('zone_id')
                and booking.get('items')):
            return VISAR_STEP_ADDRESS

        selections = booking.get('selections') or {}
        if ('extras_ids' not in selections
                and self._visar_wizard_extras_offers(booking)):
            return VISAR_STEP_EXTRAS
        if ('poliza_plan_id' not in selections
                and self._visar_wizard_poliza_context(booking)):
            return VISAR_STEP_POLIZA
        return VISAR_STEP_SCHEDULE

    @api.model
    def _visar_wizard_step_sequence(self, booking):
        """Pasos aplicables al estado actual (para el indicador "Paso X de Y").

        Los pasos de medición se infieren de los `measure_type` de las
        dimensiones elegidas; si aún no hay cobertura, se anticipan los de
        fumigación.
        """
        booking = booking or {}
        selections = booking.get('selections') or {}
        steps = [VISAR_STEP_SERVICES]
        fum = self._visar_wizard_fumigacion_selected(selections)
        if fum:
            steps += ['motivo', 'plagas', 'cobertura']

        coverage_group = self._visar_wizard_coverage_group()
        for group in self._visar_wizard_selected_groups(selections).sorted('sequence'):
            if group == coverage_group:
                continue
            if self._visar_wizard_group_needs_substep(group):
                steps.append('group_%s' % group.id)

        measure_types = {
            d.measure_type for d in self._visar_selection_dimension_ids(selections)
        }
        if fum and not selections.get('cobertura') and coverage_group:
            measure_types |= {
                d.measure_type for d in coverage_group.dimension_ids.filtered('active')
            }
        for mtype, key in (('interior', 'interior'), ('exterior', 'exterior'),
                           ('direct', 'dimensiones')):
            if mtype in measure_types:
                steps.append(key)
        if self._visar_wizard_needs_name(booking):
            steps.append(VISAR_STEP_NAME)
        steps.append(VISAR_STEP_ADDRESS)
        # Extras y póliza solo existen tras resolver zona/items y si hay qué ofrecer.
        if booking.get('zone_id') and booking.get('items'):
            if self._visar_wizard_extras_offers(booking):
                steps.append(VISAR_STEP_EXTRAS)
            if self._visar_wizard_poliza_context(booking):
                steps.append(VISAR_STEP_POLIZA)
        return steps

    @api.model
    def _visar_wizard_step_label(self, step_key):
        """Nombre corto de un paso, para ofrecerlo como "esto se puede cambiar"."""
        if step_key.startswith('group_'):
            group = self.env['visar.service.group'].sudo().browse(
                self._visar_wizard_id_list(step_key[len('group_'):])).exists()
            return group._visar_wizard_label() if group else step_key
        return _VISAR_STEP_LABELS.get(step_key, step_key)

    @api.model
    def _visar_wizard_editable_steps(self, booking):
        """Pasos que el cliente puede volver a contestar, en orden, con etiqueta.

        Es la MISMA lista que el indicador "Paso X de Y" (`_visar_wizard_step_sequence`):
        lo que se preguntó es exactamente lo que se puede corregir. Se publica con
        etiqueta porque el runtime solo tiene claves (`group_12`, `tier_7`) y
        traducirlas del otro lado sería otra regla duplicada.

        Corregir un paso NO es un modo especial: se contesta como la primera vez,
        `_visar_wizard_clear_downstream` tumba lo que dependía de la respuesta
        vieja, y el flujo sigue desde ahí. Por eso no hay "rewind" en ningún lado
        — solo volver a preguntar.
        """
        return [{'key': step, 'label': self._visar_wizard_step_label(step)}
                for step in self._visar_wizard_step_sequence(booking)]

    @api.model
    def _visar_wizard_schedule_key(self, booking):
        """Huella de lo que condiciona la AGENDA. Si no cambia, el horario sirve.

        Existe para una pregunta muy concreta: el cliente corrigió algo desde la
        pantalla de revisión — ¿hay que volver a elegir día y hora, o el horario
        que ya tenía apartado sigue valiendo?

        Depende de **quién puede hacer el trabajo**, y eso lo fija
        `_visar_service_resource_pools`: la zona y, por cada dimensión, su tipo de
        cita. Cambiar de interior a exterior cambia la dimensión y puede cambiar
        el técnico; cambiar de tramo o de plan de póliza cambia el precio y no la
        agenda (el bloque es de 1 h fija, decisión 7 del diseño 33).

        Se publica como una **cadena opaca** a propósito. El runtime no tiene que
        saber qué campos de un item importan: compara la de antes con la de ahora
        y ya. Si mañana la duración dependiera de los items, se añade aquí y el
        runtime no se entera.
        """
        booking = booking or {}
        firma = sorted(
            (int(item.get('dimension_id') or 0),
             int(item.get('appointment_type_id') or 0))
            for item in (booking.get('items') or [])
        )
        # El corte a valoración entra en la huella porque cambia el POOL: la
        # valoración tiene tipo de cita y técnicos propios. Sin esto, corregir
        # "termitas" por "cucarachas" podía dejar la misma huella —si los items
        # coincidían— y el runtime conservaría un horario apartado sobre un técnico
        # que ya no es el que va a ir.
        valuation = self._visar_wizard_requires_valuation(
            booking.get('selections') or {})
        return '%s|%s|%s' % (booking.get('zone_id') or 0, int(valuation), firma)

    @api.model
    def _visar_wizard_reapply_address(self, booking):
        """Re-resuelve zona e items con la dirección que ya se capturó.

        Cambiar un paso de arriba (cobertura, plagas, tamaño) invalida los items,
        y el único sitio donde se recalculan es el paso de la dirección. Sin esto,
        corregir "interior" por "ambos" obligaba al cliente a **volver a escribir
        su dirección**, que es la pregunta más cara del cuestionario y la que ya
        había contestado bien.

        Devuelve (booking, error). Sin dirección guardada no hace nada: es el
        cliente que todavía no ha llegado ahí.
        """
        address = (booking or {}).get('delivery_address') or {}
        if not address:
            return booking, None
        return self._visar_wizard_answer_address(booking, address)

    # ------------------------------------------------------------------
    # Extras y póliza (dependen de zona + items, no solo de selections)
    # ------------------------------------------------------------------

    @api.model
    def _visar_wizard_plagas(self, booking):
        return self._visar_selections_plagas((booking or {}).get('selections'))

    @api.model
    def _visar_wizard_extras_offers(self, booking):
        """Add-ons opcionales ofrecibles para la reserva actual."""
        booking = booking or {}
        # En valoración no hay add-ons: lo que se vende es la visita. Sin esto se
        # le ofrecían al cliente y luego `_visar_build_sale_lines` los tiraba
        # —corta en seco al ver `is_valuation`—, así que aceptaba unos extras que
        # nunca aparecían en el total. La póliza ya se guardaba así (§4.1); los
        # extras se habían quedado fuera.
        if self._visar_wizard_requires_valuation(booking.get('selections') or {}):
            return []
        zone = self.env['visar.zone'].sudo().browse(booking.get('zone_id')).exists()
        items = booking.get('items') or []
        if not zone or not items:
            return []
        return self._visar_offered_addons(
            items, zone, plagas=self._visar_wizard_plagas(booking))

    @api.model
    def _visar_wizard_extra_description(self, offer):
        """Qué dice de un add-on la línea de debajo del nombre.

        Estaba vacía, y el paso ofrecía *"Estación antirroedores"* a secas: ni
        cuántas van ni cuánto cuestan. Se aceptaba —o se rechazaba— un cargo a
        ciegas, que es justo lo que la pantalla de revisión existe para evitar.

        El precio unitario va aparte del total porque el add-on se ofrece por
        paquete (3 estaciones): sin el desglose, el total parece el precio de una.

        Delante del precio va QUÉ ES el producto, si el producto lo trae
        (`visar_addon_description`, la misma que pinta la cita web). En una sola
        línea: aquí se dice dentro de una viñeta del chat.
        """
        precio = self._visar_wizard_extra_price_text(offer)
        que_es = ' '.join((offer.get('description') or '').split())
        if not que_es:
            return precio
        if que_es[-1] not in '.!?':
            que_es += '.'
        return '%s %s' % (que_es, precio)

    @api.model
    def _visar_wizard_extras_intro(self, booking):
        """El precio del servicio, dicho ANTES de ofrecer los add-ons.

        Pedido de Visar (20-oct-2026): primero se informa cuánto cuesta el
        servicio y después se ofrecen los productos adicionales. Hasta ahora
        quien entraba por "Agendar" veía la estación antirroedores con su precio
        sin haber visto todavía el del servicio, que salía hasta el resumen.

        Es la cotización SIN los extras opcionales (los obligatorios por plaga sí
        van: son parte del servicio) y de contado, porque la póliza se pregunta
        después. Cadena vacía si no hay cifra: el paso se pinta como antes.
        """
        booking = booking or {}
        zone = self.env['visar.zone'].sudo().browse(booking.get('zone_id')).exists()
        items = booking.get('items') or []
        if not zone or not items:
            return ''
        quote = self._visar_quote_booking(
            items, zone, plagas=self._visar_wizard_plagas(booking))
        if not quote or not quote.get('total'):
            return ''
        currency = (self.env['res.currency'].browse(quote.get('currency_id')).exists()
                    or self.env.company.currency_id)
        precio = format_amount(self.env, quote['total'], currency)
        nombres = [
            label[:1].lower() + label[1:]
            for label in (g._visar_wizard_label() for g in self._visar_wizard_selected_groups(
                booking.get('selections') or {}))
            if label]
        if nombres:
            servicio = (nombres[0] if len(nombres) == 1
                        else '%s y %s' % (', '.join(nombres[:-1]), nombres[-1]))
            return _('Tu servicio de %(servicio)s queda en %(precio)s, IVA incluido.') % {
                'servicio': servicio, 'precio': precio}
        return _('Tu servicio queda en %(precio)s, IVA incluido.') % {'precio': precio}

    def _visar_wizard_extra_price_text(self, offer):
        """Cuánto cuesta el add-on, con desglose si va por paquete."""
        currency = self.env['res.currency'].browse(offer.get('currency_id'))
        if not currency:
            currency = self.env.company.currency_id
        subtotal = format_amount(self.env, offer.get('subtotal') or 0.0, currency)
        quantity = offer.get('quantity') or 1
        if quantity <= 1:
            return subtotal
        return _('%(qty)s × %(unit)s · total %(subtotal)s') % {
            'qty': int(quantity) if float(quantity).is_integer() else quantity,
            'unit': format_amount(self.env, offer.get('unit_price') or 0.0, currency),
            'subtotal': subtotal,
        }

    @api.model
    def _visar_wizard_poliza_plans(self):
        """Planes ofrecibles en el paso de póliza, en orden de presentación.

        Se leen de un parámetro de sistema para no hornear ids; por defecto, los
        planes que ya tienen lista (zona × plan) configurada.
        """
        Plan = self.env['sale.subscription.plan'].sudo()
        param = self.env['ir.config_parameter'].sudo().get_param('visar.poliza_plan_ids')
        if param:
            ids = []
            for value in param.replace(',', ' ').split():
                try:
                    ids.append(int(value))
                except (TypeError, ValueError):
                    continue
            plans = Plan.browse(ids).exists()
            if plans:
                return plans
        pricelists = self.env['product.pricelist'].sudo().search(
            [('visar_plan_id', '!=', False)])
        return pricelists.mapped('visar_plan_id').sorted('billing_period_value')

    @api.model
    def _visar_wizard_plan_period_label(self, plan):
        """Periodicidad de un plan, en espanol: "al mes", "cada 3 meses".

        NO se usa `billing_period_display_sentence`: su fuente es inglesa
        ("per month") y se traduce con el idioma del usuario que hace la llamada.
        Por RPC ese usuario esta en `en_US`, asi que el cliente recibia
        *"per year"* en mitad de una conversacion en espanol.
        """
        singular, plural = _VISAR_PERIOD_LABELS.get(
            plan.billing_period_unit, ("", "cada %s periodos"))
        value = plan.billing_period_value or 1
        return singular if value <= 1 else plural % value

    @api.model
    def _visar_wizard_periods_label(self, plan, periods):
        """"3 meses": cuantos periodos cubre el primer cobro adelantado."""
        singular, plural = _VISAR_PERIOD_NOUNS.get(
            plan.billing_period_unit, ("periodo", "periodos"))
        n = max(1, int(periods or 1)) * max(1, int(plan.billing_period_value or 1))
        return '%s %s' % (n, singular if n == 1 else plural)

    @api.model
    def _visar_wizard_poliza_label(self, offer, nombres):
        """El nombre del plan, con su periodicidad SOLO si hace falta.

        Los cuatro planes se llaman hoy igual en el catalogo (I-15), y en el chat
        eso son cuatro opciones con la MISMA etiqueta: elegir obliga a leerse las
        cuatro descripciones enteras. Anadirle la periodicidad a todos seria
        ruido cuando los nombres ya se distinguen solos, asi que se anade solo
        donde colisionan.
        """
        nombre = offer.get('name') or ''
        if nombres.count(nombre) <= 1:
            return nombre
        periodo = offer.get('period_label') or ''
        return '%s (%s)' % (nombre, periodo) if periodo else nombre

    @api.model
    def _visar_wizard_poliza_description(self, offer):
        """Que dice de un plan la linea de debajo del nombre.

        Tres datos y en este orden: **cuanto se ahorra**, cuanto y cada cuanto, y
        -solo si el primer cobro va adelantado- que se paga hoy.

        El ahorro va primero porque es lo unico de la linea que contesta la
        pregunta que el cliente se esta haciendo, que no es "cuanto cuesta" sino
        "por que me conviene".

        **Y va en PESOS, no en porcentaje** (cambio del 2-oct-2026, pedido por el
        usuario). El porcentaje era la decision original —un "ahorras $150" no se
        puede juzgar sin saber sobre que— y en la practica no funciono: las tres
        listas de precios estan al **mismo 5%**, asi que los cuatro planes
        enseñaban "Ahorro del 5%" y la cifra dejaba de distinguir entre ellos. En
        pesos si distinguen, y mucho: 34.50 al mes frente a 414 al año es la
        diferencia que el cliente esta decidiendo.

        El porcentaje se queda como respaldo para cuando no haya importe que
        enseñar. Degradar, nunca callar.

        Antes las tres cifras iban con el mismo peso y en el orden en que se
        calculan. Con cuatro planes en pantalla eso son doce numeros seguidos, y
        era el paso que mas se atragantaba al probar la conversacion entera.
        """
        currency = self.env['res.currency'].browse(offer.get('currency_id'))
        if not currency:
            currency = self.env.company.currency_id
        partes = []
        porcentaje = offer.get('saving_percent') or 0.0
        if offer.get('saving'):
            partes.append(_('Ahorras %s') % format_amount(
                self.env, offer['saving'], currency))
        elif round(porcentaje) >= 1:
            partes.append(_('Ahorro del %s%%') % int(round(porcentaje)))
        partes.append('%s %s' % (format_amount(self.env, offer['period_total'],
                                               currency),
                                 offer.get('period_label') or ''))
        # El primer cobro va ADELANTADO en los planes que cobran varios
        # periodos de entrada (3 en la mensual). Sin decirlo aqui, el cliente
        # elige "570 al mes" y se encuentra 1,710 en la liga de pago.
        periodos = offer.get('periods') or 1
        if periodos > 1:
            partes.append(_('hoy pagas %(importe)s por %(cuanto)s') % {
                'importe': format_amount(
                    self.env, offer['upfront_service_total'], currency),
                'cuanto': self._visar_wizard_periods_label(
                    offer['plan'], periodos),
            })
        return ' · '.join(p.strip() for p in partes if p.strip())

    @api.model
    def _visar_wizard_poliza_context(self, booking):
        """(zone, master, plans) si la reserva puede volverse póliza; None si no.

        Comprobación barata, sin cotizar: la usa `_visar_wizard_step_sequence`,
        que corre en CADA página del wizard.
        """
        booking = booking or {}
        if booking.get('mode') != 'wizard':
            return None
        zone = self.env['visar.zone'].sudo().browse(booking.get('zone_id')).exists()
        items = booking.get('items') or []
        if not zone or not items:
            return None
        if self._visar_wizard_requires_valuation(booking.get('selections') or {}):
            return None
        # El id puede NO venir: por WhatsApp el booking viaja por el runtime,
        # que lo rearma con una lista fija de claves y esta no esta en ella
        # (`FlowState.from_state`). Exigirlo dejaba la poliza inalcanzable
        # desde el chat -el paso se ofrecia, pero la respuesta se descartaba
        # por "plan no ofrecido" y el resumen ensenaba el precio de contado-.
        # Es un dato DERIVABLE, y el mismo `_visar_wizard_answer_address` lo
        # saca de aqui, asi que se deriva en vez de exigirlo.
        master = self.browse(booking.get('master_appointment_type_id')).exists()
        if not master:
            master = self._visar_get_master_appointment_type()
        if not master:
            return None
        # Sin lista (zona × plan) no hay precio de póliza que ofrecer.
        plans = self._visar_wizard_poliza_plans().filtered(
            lambda p: zone._visar_poliza_pricelist(p).visar_plan_id)
        if not plans:
            return None
        sale_lines = master._visar_build_sale_lines(
            items, zone, plagas=self._visar_wizard_plagas(booking),
            extra_addons=booking.get('extras_accepted'))
        Product = self.env['product.product'].sudo()
        if not any(Product.browse(l['product_id']).recurring_invoice for l in sale_lines):
            return None
        return zone, master, plans

    @api.model
    def _visar_wizard_contado_label(self, booking):
        """Lo que cuesta la reserva como servicio suelto, ya formateado, o ''.

        La misma cotización de contado contra la que se mide el ahorro de cada
        plan (`_visar_wizard_poliza_offers`), con los extras que el cliente
        aceptó: es lo que pagaría hoy si elige «Un solo servicio».
        """
        booking = booking or {}
        context = self._visar_wizard_poliza_context(booking)
        if not context:
            return ''
        zone, master, _plans = context
        quote = master._visar_quote_booking(
            booking.get('items') or [], zone, plagas=self._visar_wizard_plagas(booking),
            extra_addons=booking.get('extras_accepted'))
        if not quote or not quote.get('total'):
            return ''
        currency = (self.env['res.currency'].browse(quote.get('currency_id')).exists()
                    or self.env.company.currency_id)
        return format_amount(self.env, quote['total'], currency)

    @api.model
    def _visar_wizard_poliza_offers(self, booking):
        """Ofertas de póliza (una por plan ofrecible). Cotiza de verdad."""
        context = self._visar_wizard_poliza_context(booking)
        if not context:
            return []
        zone, master, plans = context
        items = booking.get('items') or []
        plagas = self._visar_wizard_plagas(booking)
        extras = booking.get('extras_accepted')

        base = master._visar_quote_booking(
            items, zone, plagas=plagas, extra_addons=extras)
        contado = (base or {}).get('recurring_total', 0.0)
        offers = []
        for plan in plans:
            quote = master._visar_quote_booking(
                items, zone, plagas=plagas,
                extra_addons=extras, plan=plan)
            if not quote:
                continue
            # Visitas que cubre UN periodo de facturación del plan (1 en la mensual,
            # 6 en la semestral, 12 en la anual). Lo deriva el plan de lo que el
            # cliente paga, no un campo que se pueda leer al revés — ver
            # `sale.subscription.plan._visar_visits_per_period`.
            visitas = plan._visar_visits_per_period()
            offers.append({
                'plan': plan,
                'plan_id': plan.id,
                'name': plan.name,
                'billing_label': plan.billing_period_display_sentence,
                # La moneda sale de la cotizacion, que ya la resuelve bien (lista
                # de la zona -> website -> compania). Sin ella no se puede
                # redactar el precio del plan.
                'currency_id': quote.get('currency_id'),
                'period_label': self._visar_wizard_plan_period_label(plan),
                'periods': quote['periods'],
                # Precio de la PÓLIZA = solo el servicio recurrente. Los add-ons son
                # cargo único y no se repiten cada periodo, así que meterlos en el
                # precio "al mes" lo infla y no es lo que se va a cobrar en el mes 3.
                'period_total': quote['recurring_total'],
                'addons_total': quote['addons_total'],
                'upfront_service_total': quote['upfront_service_total'],
                'upfront_total': quote['upfront_total'],
                # Ahorro frente a comprar las MISMAS visitas de contado, una por una.
                # Solo la parte recurrente, que es la única que la póliza abarata.
                #
                # Y ahí estaba el error (visto el 25-sep-2026): se comparaba el total
                # del PERIODO contra UNA visita de contado. Eso solo cuadra cuando el
                # periodo trae una visita: en la mensual salía 34.50, y en la semestral
                # (6 visitas, 3,933) y la anual (12 visitas, 7,866) la resta daba
                # negativo, el `max(0, …)` la dejaba en cero y el cliente veía la
                # etiqueta de ahorro SOLO en la mensual —justo lo que reportó Visar—.
                # Con las tres listas al mismo 5%, el ahorro real es 34.50 / 207 / 414.
                'saving': max(0.0, contado * visitas - quote['recurring_total']),
                # Y en porcentaje, que es como se dice en el chat: los pesos no
                # se pueden juzgar sin saber sobre qué. Sobre la MISMA base que el
                # ahorro, o el porcentaje saldría disparatado en los planes largos.
                'saving_percent': (
                    max(0.0, contado * visitas - quote['recurring_total'])
                    / (contado * visitas) * 100.0
                    if contado and visitas else 0.0),
                # Cuántas visitas cubre el periodo: es lo que hace comparable el
                # precio, y la plantilla lo necesita para no prometer un ahorro
                # "al mes" cuando es de todo el año.
                'visits_per_period': visitas,
                'quote': quote,
            })
        return offers

    # ------------------------------------------------------------------
    # Resumen para la pantalla de revisión
    # ------------------------------------------------------------------

    @api.model
    def _visar_wizard_summary(self, booking):
        """Qué lleva el cliente, en texto legible, y cuánto cuesta.

        Existe para la **pantalla de revisión antes de cobrar**: pedir "¿lo
        confirmo?" sin decir qué se está comprando ni cuánto cuesta es pedir un
        cheque en blanco. El runtime no puede armar esto por su cuenta —
        `selections` trae `group_ids` y `tier_7`, no nombres— y decodificarlo del
        otro lado sería otra regla duplicada.

        Devuelve {'lines': [str], 'total': float|None, 'currency': str|None}.
        El total es **con IVA incluido** (`amount_total`), que es el único que el
        cliente reconoce; nunca el subtotal.
        """
        booking = booking or {}
        selections = booking.get('selections') or {}
        items = booking.get('items') or []

        if self._visar_wizard_requires_valuation(selections):
            # En un corte **no se vende el servicio, se vende la visita**, así
            # que el resumen no puede enseñar el grupo ni los metros: describen
            # algo que no se está cobrando.
            #
            # Antes salía así, con el total correcto de 500 debajo:
            #     • Fumigación
            #     • Visita de valoración técnica
            #     • Visita de valoración técnica
            # El grupo sobra, y la línea salía DOS veces: desde que el corte
            # tiene sus propios items (`_visar_wizard_valuation_items`), esa
            # lista ya produce su etiqueta y el `append` de aquí la repetía.
            # En la pantalla que existe para que nadie firme un cheque en
            # blanco, tres líneas para una cosa es exactamente lo contrario.
            lines = [_('Visita de valoración técnica')]
        else:
            lines = [group._visar_wizard_label()
                     for group in self._visar_wizard_selected_groups(selections)]
            linea_plaga = self._visar_wizard_summary_plaga(selections)
            if linea_plaga:
                lines.append(linea_plaga)
            if items:
                lines += [label
                          for label in self._visar_metros_labels(items) if label]
            lines += self._visar_wizard_summary_extras(booking)

        zone = self.env['visar.zone'].sudo().browse(booking.get('zone_id')).exists()
        total = currency = poliza = None
        if items and zone:
            plan = self.env['sale.subscription.plan'].sudo().browse(
                int(selections.get('poliza_plan_id') or 0)).exists()
            quote = self._visar_quote_booking(
                items, zone,
                plagas=self._visar_wizard_plagas(booking),
                extra_addons=booking.get('extras_accepted'),
                plan=plan or None)
            if quote:
                # Con póliza, lo que se cobra HOY no es lo recurrente: enseñar el
                # "al mes" como si fuera el cargo sería mentir sobre el cobro.
                total = quote.get('upfront_total') or quote.get('total')
                # La moneda sale de la cotizacion, que ya la resuelve bien
                # (lista de la zona -> website -> compania). `visar.zone` NO
                # tiene `company_id`: calcularla aqui por segunda vez reventaba
                # el paso de la direccion con AttributeError.
                currency = (
                    self.env['res.currency'].browse(quote.get('currency_id'))
                    or self.env.company.currency_id).name
                if plan and quote.get('recurring_total'):
                    lines.append(_('Suscripción: %(plan)s') % {'plan': plan.name})
                    # Un total a secas miente por omision en una poliza: son
                    # DOS cifras -lo que se cobra hoy y lo que se repite- y el
                    # cliente necesita las dos antes de pagar.
                    poliza = {
                        'plan_name': plan.name,
                        'periods': quote['periods'],
                        'recurring_total': quote['recurring_total'],
                        'period_label': self._visar_wizard_plan_period_label(plan),
                        'periods_label': self._visar_wizard_periods_label(
                            plan, quote['periods']),
                    }
        return {'lines': lines, 'total': total, 'currency': currency,
                'poliza': poliza}

    @api.model
    def _visar_wizard_summary_plaga(self, selections):
        """La línea del resumen que dice para qué es la fumigación.

        Pedido de Visar (16-oct-2026): en correctivo, las plagas que se van a
        tratar; en preventivo basta con decirlo, porque la «protección general»
        marca todo el catálogo y enumerarlo no le dice nada al cliente.
        """
        if not self._visar_wizard_fumigacion_selected(selections):
            return ''
        motivo = selections.get('motivo')
        if motivo == 'preventivo':
            return _('Servicio preventivo')
        if motivo != 'correctivo':
            return ''
        codigos = selections.get('servicio_plaga') or []
        if isinstance(codigos, str):
            codigos = [c for c in codigos.split(',') if c]
        # Con las archivadas: la reserva pudo empezarse antes de archivarla.
        catalogo = self.env['visar.plaga'].sudo().with_context(
            active_test=False).search([('code', 'in', codigos)])
        nombres = [plaga.name for plaga in catalogo]
        if not nombres:
            return _('Servicio correctivo')
        if len(nombres) == 1:
            return _('Plaga a tratar: %(plagas)s') % {'plagas': nombres[0]}
        ultima = nombres[-1]
        conj = 'e' if ultima.lower().startswith(('i', 'hi')) else 'y'
        return _('Plagas a tratar: %(plagas)s') % {
            'plagas': '%s %s %s' % (', '.join(nombres[:-1]), conj, ultima)}

    @api.model
    def _visar_wizard_summary_extras(self, booking):
        """Una línea del resumen por cada producto adicional ACEPTADO.

        Faltaban (Visar, 12-oct-2026): quien aceptaba la estación antirroedores
        veía un total más alto que la suma de lo que el resumen enumeraba, sin
        nada que lo explicara. Sin adicionales aceptados no añade nada.

        El precio es el mismo texto con el que se le ofreció
        (`_visar_wizard_extra_price_text`), para que reconozca la cifra.
        """
        aceptados = {
            extra.get('product_id')
            for extra in (booking or {}).get('extras_accepted') or []
            if isinstance(extra, dict)}
        if not aceptados:
            return []
        return [
            _('Adicional: %(name)s, %(price)s') % {
                'name': offer.get('name') or '',
                'price': self._visar_wizard_extra_price_text(offer)}
            for offer in self._visar_wizard_extras_offers(booking)
            if offer.get('product_id') in aceptados]

    # ------------------------------------------------------------------
    # Dirección
    # ------------------------------------------------------------------

    @api.model
    def _visar_wizard_resolve_address(self, values):
        """(zone, address, error). Ciudad y estado se derivan del CP en el servidor."""
        keys = ('street', 'ext_num', 'int_num', 'neighborhood', 'zip')
        address = {key: ((values or {}).get(key) or '').strip() for key in keys}
        required = ('street', 'ext_num', 'neighborhood', 'zip')
        if any(not address.get(key) for key in required):
            return self.env['visar.zone'], address, _(
                'Completa calle, número exterior, colonia y código postal.')
        CpModel = self.env['visar.zone.cp'].sudo()
        cp_record = CpModel._get_cp_record(address['zip'])
        if not cp_record or not cp_record.zone_id:
            # El CP que alguien intentó agendar y no se pudo atender es el dato
            # más caro del reporte de expansión: esta persona no preguntó, LLEGÓ
            # HASTA LA DIRECCIÓN. Se registra antes de devolver el error.
            self._visar_registrar_cp_consultado(address['zip'], 'cobertura')
            return self.env['visar.zone'], address, _(
                'No damos servicio en el código postal %s. Contáctanos.'
            ) % address['zip']
        address['zip'] = CpModel._normalize_cp(address['zip'])
        address['city'] = cp_record.municipality or ''
        address['state'] = 'Nuevo León'
        self._visar_registrar_cp_consultado(address['zip'], 'agendado')
        return cp_record.zone_id, address, None

    @api.model
    def _visar_wizard_cp_sin_cobertura(self, address):
        """¿La direccion esta completa y su CP no tiene zona?"""
        if not all((address or {}).get(k) for k in
                   ('street', 'ext_num', 'neighborhood', 'zip')):
            return False
        cp_record = self.env['visar.zone.cp'].sudo()._get_cp_record(address['zip'])
        return not cp_record or not cp_record.zone_id

    @api.model
    def _visar_wizard_texto_sin_cobertura(self, cp):
        """Lo que lee por WhatsApp quien da un CP sin servicio."""
        params = self.env['ir.config_parameter'].sudo()
        texto = (params.get_param(SIN_COBERTURA_PARAM) or '').strip() \
            or SIN_COBERTURA_DEFAULT
        try:
            texto = texto.format(cp=cp)
        except (KeyError, IndexError, ValueError):
            texto = SIN_COBERTURA_DEFAULT.format(cp=cp)
        pregunta = (params.get_param(OTRA_DIRECCION_PARAM) or '').strip() \
            or OTRA_DIRECCION_DEFAULT
        return f"{texto}\n\n{pregunta}"

    @api.model
    def _visar_registrar_cp_consultado(self, cp, motivo):
        """Anota el CP en el reporte de interés por código postal.

        Va AQUÍ y no en `_visar_wizard_answer_address` porque este método es el
        único sitio por el que pasan los dos canales: el controlador del sitio web
        lo llama por su cuenta (`_visar_resolve_address_zone`) y nunca entra al
        paso del agente. Engancharlo arriba habría dejado fuera todas las
        reservas web, que son justamente las que dicen dónde se presta servicio.

        El teléfono y el canal llegan por CONTEXTO, no por parámetro: la firma la
        comparten tres llamadores y solo uno de ellos tiene teléfono a mano
        (`agent_booking_step`, que lo pone con `with_context`). Sin contexto se
        asume web, que es de dónde vienen los llamadores que no lo ponen.
        """
        self.env['visar.cp.interes']._visar_registrar(
            cp,
            phone=self.env.context.get('visar_cp_phone'),
            origen=self.env.context.get('visar_cp_origen') or 'web',
            motivo=motivo,
        )

    # ------------------------------------------------------------------
    # Normalización de la respuesta de un paso
    # ------------------------------------------------------------------
    #
    # Es la tercera pieza que no se puede duplicar. "Protección general" activa
    # las tres categorías; "termitas" corta a valoración; una banda de exterior
    # fuera del tabulador también. Si el runtime armara `selections` por su
    # cuenta, esas reglas quedarían solo en el web.
    #
    # Devuelve (booking, error). `error` es None o
    # {'code', 'message', ...extras}: el controlador lo pinta en la plantilla del
    # paso y el agente se lo dice al cliente. Ninguno lanza.

    @api.model
    def _visar_wizard_id_list(self, values):
        """Lista de enteros, descartando lo que no lo sea."""
        if values in (None, False, ''):
            return []
        if not isinstance(values, (list, tuple, set)):
            values = [values]
        ids = []
        for value in values:
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        return ids

    @api.model
    def _visar_wizard_error(self, code, message, **extra):
        return dict({'code': code, 'message': message}, **extra)

    @api.model
    def _visar_wizard_apply_answer(self, booking, step_key, answer):
        """Aplica la respuesta de un paso. Devuelve (booking, error)."""
        booking = dict(booking or {})
        answer = answer or {}
        handler = {
            VISAR_STEP_SERVICES: self._visar_wizard_answer_services,
            'motivo': self._visar_wizard_answer_motivo,
            'plagas': self._visar_wizard_answer_plagas,
            'cobertura': self._visar_wizard_answer_cobertura,
            'dimensiones': self._visar_wizard_answer_dimensiones,
            'interior': self._visar_wizard_answer_interior,
            'exterior': self._visar_wizard_answer_exterior,
            VISAR_STEP_VALUATION: self._visar_wizard_answer_valuation,
            VISAR_STEP_ADDRESS: self._visar_wizard_answer_address,
            VISAR_STEP_NAME: self._visar_wizard_answer_nombre,
            VISAR_STEP_EXTRAS: self._visar_wizard_answer_extras,
            VISAR_STEP_POLIZA: self._visar_wizard_answer_poliza,
        }.get(step_key)
        if handler is None and step_key.startswith('group_'):
            return self._visar_wizard_answer_group(booking, step_key, answer)
        if handler is None:
            return booking, self._visar_wizard_error(
                'unknown_step', _('Ese paso no existe: %s') % step_key)
        return handler(booking, answer)

    @api.model
    def _visar_wizard_answer_services(self, booking, answer):
        Group = self.env['visar.service.group'].sudo()
        offered = self._visar_wizard_groups()
        crudo = answer.get('group_ids')
        crudo = crudo if isinstance(crudo, (list, tuple)) else [crudo]
        if VISAR_SERVICIO_VALORACION in [str(v) for v in crudo]:
            # Pidió la valoración por su nombre. Gana aunque venga junto a un
            # grupo ("una valoración para fumigar"): preguntarle después si es
            # preventivo o qué plaga ve es justo lo que vino a evitarse, y el
            # técnico lo ve en sitio. Las claves del corte van en `updates`
            # porque el commit de este paso las limpia antes de aplicarlas.
            return self._visar_wizard_commit(booking, VISAR_STEP_SERVICES, {
                'group_ids': [],
                'dimension_ids': [],
                'requiere_valoracion': True,
                'motivo_valoracion': VISAR_MOTIVO_VALORACION_PEDIDA,
            }), None
        ids = self._visar_wizard_id_list(
            [v for v in crudo if str(v) != VISAR_SERVICIO_COMBO])
        if VISAR_SERVICIO_COMBO in [str(v) for v in crudo]:
            # El combo es un atajo: suma sus grupos a lo que venga con él.
            # Sin repetir: "fumigación y el combo" nombra fumigación dos veces.
            ids = list(dict.fromkeys(
                ids + self._visar_wizard_combo_groups().ids))
        # No se confía en lo que llega: solo grupos realmente ofrecidos.
        groups = Group.browse([i for i in ids if i in offered.ids]).exists()
        if not groups:
            return booking, self._visar_wizard_error(
                'no_service', _('Dime al menos un servicio.'))
        return self._visar_wizard_commit(booking, VISAR_STEP_SERVICES, {
            'group_ids': groups.ids,
            'dimension_ids': self._visar_wizard_auto_dimensions(groups, []),
        }), None

    @api.model
    def _visar_wizard_answer_group(self, booking, step_key, answer):
        selections = booking.get('selections') or {}
        try:
            group_id = int(step_key[len('group_'):])
        except (TypeError, ValueError):
            return booking, self._visar_wizard_error(
                'unknown_step', _('Ese paso no existe: %s') % step_key)
        group = self.env['visar.service.group'].sudo().browse(group_id).exists()
        if not group or group.id not in (selections.get('group_ids') or []):
            return booking, self._visar_wizard_error(
                'group_not_selected', _('Ese servicio no está entre los elegidos.'))

        valid_ids = group.dimension_ids.filtered('active').ids
        chosen = [d for d in self._visar_wizard_id_list(answer.get('dimension_ids'))
                  if d in valid_ids]
        if not chosen:
            return booking, self._visar_wizard_error(
                'no_dimension', _('Dime al menos una opción.'))
        # Conserva las dimensiones de OTROS grupos y fija las de este.
        current = set(selections.get('dimension_ids') or [])
        current.update(chosen)
        current.difference_update(set(valid_ids) - set(chosen))
        return self._visar_wizard_commit(
            booking, step_key, {'dimension_ids': list(current)}), None

    @api.model
    def _visar_wizard_answer_motivo(self, booking, answer):
        motivo = answer.get('motivo')
        if motivo not in ('preventivo', 'correctivo'):
            return booking, self._visar_wizard_error(
                'bad_motivo', _('Indica si es preventivo o correctivo.'))
        return self._visar_wizard_commit(booking, 'motivo', {'motivo': motivo}), None

    @api.model
    def _visar_proteccion_general_descripcion(self, catalogo):
        """«Las tres: rastreros, voladores y roedores», con las que haya."""
        nombres = [(plaga.name or '').lower() for plaga in catalogo]
        if not nombres:
            return ''
        if len(nombres) == 1:
            return nombres[0].capitalize()
        cuantas = {2: _('Las dos'), 3: _('Las tres')}.get(len(nombres), _('Todas'))
        ultima = nombres[-1]
        # "y" pasa a "e" ante i-/hi- ("voladores e insectos").
        conj = 'e' if ultima.startswith(('i', 'hi')) else 'y'
        return '%s: %s %s %s' % (cuantas, ', '.join(nombres[:-1]), conj, ultima)

    @api.model
    def _visar_wizard_answer_plagas(self, booking, answer):
        selections = booking.get('selections') or {}
        motivo = selections.get('motivo')
        raw = answer.get('servicio_plaga')
        if isinstance(raw, str):
            raw = [raw]
        chosen = set(raw or [])
        catalogo = self.env['visar.plaga']._visar_ofrecidas().mapped('code')
        categories = [c for c in catalogo if c in chosen]

        # Protección general (rama preventiva): activa todas, sin corte.
        if 'proteccion_general' in chosen:
            categories = list(catalogo)

        # Cortes a valoración: SOLO en la rama correctiva. En preventivo el
        # cliente no está reportando una plaga, está contratando protección.
        cut_reason = False
        if motivo == 'correctivo':
            for option, reason in VISAR_PLAGA_CUTS:
                if option in chosen:
                    cut_reason = reason
                    break

        if not categories and not cut_reason:
            return booking, self._visar_wizard_error(
                'no_plaga', _('Dime al menos una opción.'))

        updates = {
            'servicio_plaga': categories,
            'roedores': 'si' if 'roedores' in categories else 'no',
            # Flags de upsell candidato (guardados para fase posterior, sin UI aún).
            'upsell_cebaderos': 'roedores' in categories,
            'upsell_tapon': 'rastreros' in categories,
            'upsell_guardapolvo': 'rastreros' in categories,
        }
        if cut_reason:
            updates['requiere_valoracion'] = True
            updates['motivo_valoracion'] = cut_reason
        return self._visar_wizard_commit(booking, 'plagas', updates), None

    @api.model
    def _visar_wizard_answer_cobertura(self, booking, answer):
        selections = booking.get('selections') or {}
        coverage = answer.get('cobertura')
        if coverage not in ('interior', 'exterior', 'ambos'):
            return booking, self._visar_wizard_error(
                'bad_cobertura',
                _('Indica si fumigamos interior, exterior o ambos.'))
        fum_group = self._visar_wizard_coverage_group()
        fum_dim_ids = (set(fum_group.dimension_ids.filtered('active').ids)
                       if fum_group else set())
        chosen_dim_ids = self._visar_wizard_fum_dimensions_for_coverage(coverage).ids
        # Conserva las dimensiones de otros grupos y fija las de fumigación.
        current = [d for d in (selections.get('dimension_ids') or [])
                   if d not in fum_dim_ids]
        current += chosen_dim_ids
        return self._visar_wizard_commit(booking, 'cobertura', {
            'cobertura': coverage,
            'dimension_ids': current,
        }), None

    @api.model
    def _visar_wizard_answer_dimensiones(self, booking, answer):
        selections = booking.get('selections') or {}
        sections = self._visar_wizard_dimension_sections(selections)
        tiers = answer.get('tiers') or answer
        updates = {}
        for section in sections:
            tier_id = tiers.get(section['field_name'])
            valid_ids = section['tiers'].ids
            try:
                tier_id = int(tier_id or 0)
            except (TypeError, ValueError):
                tier_id = 0
            if tier_id not in valid_ids:
                return booking, self._visar_wizard_error(
                    'no_tier', _('Dime los metros cuadrados de cada servicio.'))
            updates[section['field_name']] = tier_id
        return self._visar_wizard_commit(booking, 'dimensiones', updates), None

    @api.model
    def _visar_wizard_answer_interior(self, booking, answer):
        selections = booking.get('selections') or {}
        sections = self._visar_wizard_dimension_sections(
            selections, measure_type='interior')
        mode = answer.get('interior_mode')
        updates = {'interior_niveles': answer.get('interior_niveles') or ''}

        if mode == 'sabe':
            for section in sections:
                try:
                    tier_id = int(answer.get(section['field_name']) or 0)
                except (TypeError, ValueError):
                    tier_id = 0
                if tier_id not in section['tiers'].ids:
                    return booking, self._visar_wizard_error(
                        'no_tier', _('Dime los metros cuadrados de cada servicio.'))
                updates[section['field_name']] = tier_id
        elif mode == 'estima':
            def _num(key):
                try:
                    return max(int(answer.get(key) or 0), 0)
                except (TypeError, ValueError):
                    return 0
            rec, ban = _num('rec'), _num('ban')
            niv, gar = max(_num('niv'), 1), _num('gar')
            predio = _num('predio')
            if rec <= 0:
                return booking, self._visar_wizard_error(
                    'no_rooms', _('Indica al menos el número de recámaras.'))
            m2 = self.env['visar.estimator.factor'].sudo()._visar_estimate_interior_m2(
                rec, ban, niv, gar, predio)
            for section in sections:
                tier = self._visar_wizard_tier_for_m2(section['dimension'], m2)
                if not tier:
                    return booking, self._visar_wizard_error(
                        'no_tier_for_m2',
                        _('No pudimos estimar el tamaño. Intenta con el rango directo.'))
                updates[section['field_name']] = tier.id
            updates.update({
                'interior_estimado_m2': m2,
                'interior_proxy': {'rec': rec, 'ban': ban, 'niv': niv,
                                   'gar': gar, 'predio': predio},
            })
        else:
            return booking, self._visar_wizard_error(
                'bad_interior_mode',
                _('Indica si conoces tus metros cuadrados o si prefieres estimarlos.'))

        return self._visar_wizard_commit(booking, 'interior', updates), None

    @api.model
    def _visar_wizard_answer_exterior(self, booking, answer):
        selections = booking.get('selections') or {}
        exterior_dims = self._visar_wizard_dims_by_measure(selections, 'exterior')
        Band = self.env['visar.measure.band'].sudo()
        bands = Band._visar_exterior_bands()
        try:
            band = Band.browse(int(answer.get('band_id') or 0)).exists()
        except (TypeError, ValueError):
            band = Band.browse()
        if band not in bands:
            return booking, self._visar_wizard_error(
                'bad_band', _('Dime cuántos metros cuadrados mide tu jardín o exterior.'))

        updates = {
            'exterior_band_id': band.id,
            'exterior_rodea': answer.get('exterior_rodea') or '',
        }
        if band.is_valuation:
            updates['requiere_valoracion'] = True
            updates['motivo_valoracion'] = 'area_excede_limite'
        else:
            for dimension in exterior_dims:
                tier = self._visar_wizard_tier_for_m2(dimension, band.m2_ref)
                if not tier:
                    return booking, self._visar_wizard_error(
                        'no_tier_for_band',
                        _('No hay un rango configurado para ese tamaño. Contáctanos.'))
                updates[dimension._visar_tier_field_name()] = tier.id
        return self._visar_wizard_commit(booking, 'exterior', updates), None

    @api.model
    def _visar_wizard_answer_address(self, booking, answer):
        """Resuelve zona, items y pools. Es el paso que "cierra" el cuestionario.

        No pasa por `_visar_wizard_commit`, así que `_visar_wizard_clear_downstream`
        no corre aquí: si el CP cambió de zona hay que soltar a mano el plan
        elegido, que se cotizó contra la zona anterior. (Los extras se sueltan
        solos: no se arrastran al payload nuevo.)
        """
        selections = dict(booking.get('selections') or {})

        # Lo que escribió el cliente se valida ANTES que la configuración: si la
        # dirección viene incompleta, eso es lo que hay que decirle, no "falta
        # configurar el tipo de cita".
        zone, address, error = self._visar_wizard_resolve_address(answer)
        if error and not zone and self._visar_wizard_cp_sin_cobertura(address):
            return booking, self._visar_wizard_error(
                'out_of_coverage', error, address=address, cp=address['zip'],
                agente=self._visar_wizard_texto_sin_cobertura(address['zip']))
        if error:
            return booking, self._visar_wizard_error(
                'bad_address', error, address=address)

        master = self._visar_get_master_appointment_type()
        if not master:
            return booking, self._visar_wizard_error(
                'config_missing', _('Falta configurar el tipo de cita.'))

        # En valoración lo que se vende es la VISITA, no los servicios: no hay
        # tramos elegidos que resolver, y los técnicos salen del pool de valoración
        # y no del cruce por dimensión. Es la misma bifurcación que ya hace
        # `_agent_slot_tree` al ofrecer horarios.
        valuation = self._visar_wizard_requires_valuation(selections)
        if valuation:
            items = self._visar_wizard_valuation_items()
            if not items:
                # Falta el producto o el tipo de cita de valoración: es
                # configuración, no una respuesta mala del cliente. Decirle
                # "no se pudieron resolver los servicios" le haría corregir algo
                # que no está mal.
                return booking, self._visar_wizard_error(
                    'config_missing',
                    _('Falta configurar la visita de valoración.'))
            pools = {}
            valuation_type = self._visar_get_valuation_appointment_type()
            if not valuation_type._visar_eligible_resources(zone):
                return booking, self._visar_wizard_error(
                    'no_resources',
                    _('No tenemos técnicos disponibles para una valoración en tu zona.'),
                    address=address,
                    missing_services=[_('Visita de valoración técnica')],
                    zone_id=zone.id)
        else:
            items = self._visar_resolve_wizard_items(selections)
            if not items:
                return booking, self._visar_wizard_error(
                    'no_items',
                    _('No se pudieron resolver los servicios seleccionados.'),
                    address=address)

            pools, missing = self._visar_service_resource_pools(zone, items)
            if missing:
                return booking, self._visar_wizard_error(
                    'no_resources',
                    _('No tenemos técnicos disponibles para ese servicio en tu zona.'),
                    address=address, missing_services=missing, zone_id=zone.id)

        # Cambiar de zona invalida lo que se cotizó contra la anterior. Si la zona
        # es la misma, los extras aceptados SOBREVIVEN: este método se vuelve a
        # llamar cada vez que se corrige un paso de arriba (para recalcular los
        # items), y tirarlos ahí le volvía a preguntar por unos add-ons que ya
        # había contestado.
        previous_zone_id = booking.get('zone_id')
        misma_zona = previous_zone_id == zone.id
        if previous_zone_id and not misma_zona:
            for key in _VISAR_POLIZA_KEYS:
                selections.pop(key, None)

        return {
            # El modo lo fija QUIEN resuelve los items, que es este paso. Con
            # `valuation`, `_visar_wizard_poliza_context` corta sola (mira el modo)
            # y `_agent_booking_context` resuelve el tipo de cita y el precio de la
            # valoración en vez de los del servicio.
            'mode': 'valuation' if valuation else 'wizard',
            'master_appointment_type_id': master.id,
            'zone_id': zone.id,
            'delivery_address': address,
            'selections': selections,
            'items': items,
            'extras_accepted': (booking.get('extras_accepted') or []) if misma_zona else [],
            'service_pools': {key: pool.ids for key, pool in pools.items()},
        }, None

    @api.model
    def _visar_wizard_answer_valuation(self, booking, answer):
        """Acusar el aviso de valoración. No elige nada: dice "sí, adelante".

        Es el único paso que no recoge un dato del cliente sino que le da uno
        nuestro (el precio de la visita y por qué hace falta). Lo que se guarda es
        que ya se le dijo — sin eso, el aviso se repetiría en bucle, que es la
        otra mitad del fallo de I-17.

        `_visar_wizard_commit` corre `_visar_wizard_clear_downstream('valuation')`,
        que no tiene entrada en `_VISAR_STEP_CLEARS` y por tanto no limpia nada.
        Correcto: acusar un aviso no invalida ninguna respuesta anterior.
        """
        if not self._visar_wizard_requires_valuation(
                (booking or {}).get('selections') or {}):
            # Ya no hay corte que avisar (el cliente corrigió el paso de arriba
            # mientras tanto). No es un error del cliente: se sigue sin marcar.
            return booking, None
        return self._visar_wizard_commit(
            booking, VISAR_STEP_VALUATION, {'valuation_ack': True}), None

    @api.model
    def _visar_wizard_answer_nombre(self, booking, answer):
        """Nombre del cliente nuevo. Valida poco, pero valida.

        No se acepta cualquier cosa: este texto acaba siendo el `res.partner` con
        el que se factura y el nombre que ve el técnico en su hoja de ruta. Una
        respuesta de dos letras o un número suelto casi siempre es el cliente
        contestando otra cosa (o tocando un botón viejo), y arreglarlo después es
        una ficha duplicada que nadie limpia.
        """
        nombre = ' '.join((answer.get('nombre') or '').split())
        if len(nombre) < 3 or not any(ch.isalpha() for ch in nombre):
            return booking, self._visar_wizard_error(
                'bad_name', _('¿Me confirmas tu nombre completo?'))
        # Nombre Y apellido (19-oct-2026): dos clientes «Ana» son dos fichas
        # que nadie distingue en el CRM ni en la hoja del técnico.
        if not visar_nombre_completo(nombre):
            return booking, self._visar_wizard_error(
                'name_incomplete', _('¿Me compartes también tus apellidos?'))
        return self._visar_wizard_commit(
            booking, VISAR_STEP_NAME, {'nombre': nombre}), None

    @api.model
    def _visar_wizard_answer_extras(self, booking, answer):
        offers = self._visar_wizard_extras_offers(booking)
        offered_by_id = {o['product_id']: o for o in offers}
        chosen = set(self._visar_wizard_id_list(answer.get('extra_ids')))
        # No se confía en lo que llega: solo lo que de verdad se ofreció, y con la
        # cantidad de la oferta (no la que mande el cliente).
        aceptados = [pid for pid in chosen if pid in offered_by_id]
        # `extras_ids` queda en `selections` para que el paso se sepa CONTESTADO
        # aunque no se haya aceptado nada. Es lo que evita volver a preguntarlo al
        # corregir otra cosa.
        booking = self._visar_wizard_commit(
            booking, VISAR_STEP_EXTRAS, {'extras_ids': aceptados})
        booking['extras_accepted'] = [
            {'product_id': pid, 'quantity': offered_by_id[pid]['quantity']}
            for pid in aceptados
        ]
        return booking, None

    @api.model
    def _visar_wizard_answer_poliza(self, booking, answer):
        offers = self._visar_wizard_poliza_offers(booking)
        offered_ids = {o['plan_id'] for o in offers}
        chosen = self._visar_wizard_id_list(answer.get('plan_id'))
        plan_id = chosen[0] if chosen and chosen[0] in offered_ids else False
        return self._visar_wizard_commit(
            booking, VISAR_STEP_POLIZA, {'poliza_plan_id': plan_id}), None

    # ------------------------------------------------------------------
    # Opciones válidas de un paso
    # ------------------------------------------------------------------
    #
    # Todo serializable: lo consume el runtime por RPC. Sin esto el agente
    # tendría que derivar las opciones del catálogo por su cuenta y volvería a
    # duplicar reglas (qué plagas se ofrecen según el motivo, qué tramos existen
    # para esta dimensión, qué planes tienen lista de precios en esta zona).
    #
    # `kind` le dice al canal CÓMO preguntar, no con qué widget:
    #   'single'  — elegir una      'multi' — elegir varias
    #   'measure' — medición (modo directo o estimado)
    #   'text'    — captura libre guiada (dirección)
    #   'terminal'— no se pregunta nada (valoración, horario)

    @api.model
    def _visar_wizard_tier_options(self, tiers):
        """Tramos del tabulador, con el paréntesis del nombre bajado a subtítulo.

        Los tramos se llaman *"Más de 1,000 m² (valoración técnica)"*, y una fila
        de WhatsApp son 24 caracteres: al cliente le llegaba **"Más de 1,000 m²
        (valo…"**, cortado justo donde empieza lo que había que entender. El
        paréntesis no se pierde, se mueve al subtítulo —que admite 72— y ahí se
        lee entero.

        La condición sale del FLAG (`is_valuation` / `is_free`), no del texto del
        paréntesis: parsear el nombre para saber qué significa sería adivinar
        sobre un campo que un consultor puede reescribir desde el backend.
        """
        return [{
            'value': tier.id,
            'label': self._visar_wizard_tier_label(tier),
            'description': self._visar_wizard_tier_description(tier),
            'm2_min': tier.m2_min,
            'm2_max': tier.m2_max,
            'is_free': tier.is_free,
            'is_valuation': tier.is_valuation,
        } for tier in tiers]

    @api.model
    def _visar_wizard_tier_label(self, tier):
        """El nombre del tramo sin el paréntesis final."""
        name = tier.name or ('%g - %g m2' % (tier.m2_min, tier.m2_max))
        return _VISAR_TRAILING_PAREN.sub('', name).strip() or name

    @api.model
    def _visar_wizard_tier_description(self, tier):
        """Lo que hay que saber del tramo antes de elegirlo."""
        if tier.is_valuation:
            return _('Requiere visita de valoración técnica')
        if tier.is_free:
            return _('Incluido sin costo')
        return ''

    @api.model
    def _visar_wizard_measure_sections(self, selections, measure_type):
        """Secciones de medición, ya serializadas."""
        return [{
            'dimension_id': section['dimension_id'],
            'label': section['label'],
            'field_name': section['field_name'],
            'options': self._visar_wizard_section_options(section, selections),
        } for section in self._visar_wizard_dimension_sections(
            selections, measure_type=measure_type)]

    @api.model
    def _visar_wizard_section_options(self, section, selections):
        """Opciones de una sección, sin prometer "incluido" cuando no lo está.

        El jardín chico va incluido SOLO si también se fumiga el interior
        (`appointment.type._visar_item_included_free`). En un "solo exterior" ese
        tramo se cobra, y ofrecerlo como "Incluido sin costo" sería anunciar un
        precio que el paso siguiente desmiente.
        """
        options = self._visar_wizard_tier_options(section['tiers'])
        dimension = section['dimension']
        if dimension.measure_type != 'exterior':
            return options
        elegidas = self.env['appointment.type']._visar_selection_dimension_ids(selections)
        con_interior = any(
            d.measure_type == 'interior' and d.product_tmpl_id == dimension.product_tmpl_id
            for d in elegidas)
        hay_interior = self.env['visar.service.dimension'].sudo().search_count([
            ('product_tmpl_id', '=', dimension.product_tmpl_id.id),
            ('measure_type', '=', 'interior')])
        if con_interior or not hay_interior:
            return options
        for option in options:
            if option['is_free']:
                option['is_free'] = False
                option['description'] = ''
        return options

    @api.model
    # ------------------------------------------------------------------
    # Vocabulario del cliente: lo del codigo + lo que anadio un consultor
    # ------------------------------------------------------------------

    @api.model
    def _visar_vocabulario_pasos(self):
        """Los pasos que admiten vocabulario, en el orden del cuestionario."""
        return list(_VISAR_VOCABULARIO_BASE)

    @api.model
    def _visar_vocabulario_claves(self, paso):
        """Las claves validas de un paso, para validar y para ensenarlas.

        `services` es dinamico: sus claves son los `code` de los grupos de
        servicio, que viven en la base. `plagas` lo es a medias: a las que fija
        el codigo se suman las del catalogo `visar.plaga`, para que una plaga
        dada de alta desde Odoo tambien pueda tener sus palabras. Los demas los
        fija el codigo.
        """
        if paso == VISAR_STEP_SERVICES:
            return ([g.code for g in self._visar_wizard_groups() if g.code]
                    + [VISAR_SERVICIO_COMBO, VISAR_SERVICIO_VALORACION])
        claves = list(_VISAR_VOCABULARIO_BASE.get(paso) or ())
        if paso == 'plagas':
            claves += [code for code in
                       self.env['visar.plaga']._visar_ofrecidas().mapped('code')
                       if code not in claves]
        return claves

    @api.model
    def _visar_vocabulario_lineas(self, texto):
        """Una palabra o frase por linea. Sin vacias y sin repetidas."""
        vistas, salida = set(), []
        for linea in (texto or '').splitlines():
            palabra = linea.strip()
            limpia = _visar_vocab_norm(palabra)
            if limpia and limpia not in vistas:
                vistas.add(limpia)
                salida.append(palabra)
        return salida

    @api.model
    def _visar_vocabulario_originales(self, paso, clave):
        """Las palabras DE FABRICA de una opcion, las del codigo.

        Siguen siendo el suelo recuperable: lo que afirman las pruebas, lo que
        sirve en una base recien creada, y lo que devuelve el boton «Restaurar
        valores originales». Lo que dejaron de ser -desde el 29-sep-2026- es lo
        que el agente usa cuando hay un registro en Odoo diciendo otra cosa.
        """
        return list((_VISAR_VOCABULARIO_BASE.get(paso) or {}).get(clave) or ())

    @api.model
    def _visar_vocabulario_overlay(self):
        """{(paso, clave): [palabras]} segun los registros ACTIVOS de Odoo.

        Una sola lectura por llamada a `_visar_wizard_step_options`, que es una
        por mensaje del cliente.

        **Una clave presente MANDA, aunque su lista venga vacia.** Esa es toda
        la diferencia con la version aditiva de antes: `(paso, clave) in overlay`
        significa "de esto se encarga Odoo", y una lista vacia es una respuesta
        legitima -la opcion no reconoce ninguna palabra, como `valuation`-. Si
        se saltaran las vacias, vaciar una opcion desde la pantalla resucitaria
        en silencio las palabras del codigo, que es justo lo que se viene a
        arreglar.

        Los archivados no entran (`search` filtra por `active`), y eso ahora
        significa "vuelve a los valores de fabrica", no "no sumes nada".
        """
        overlay = {}
        if 'visar.agent.vocabulario' not in self.env:
            # Modulo nuevo en disco y viejo en la BD: es la ventana que se abre
            # entre editar `/opt/custom` -que ES el addons path de produccion- y
            # correr el `-u`. Cualquier reinicio de odoo cae aqui, y el
            # cuestionario tiene que seguir con el vocabulario del codigo en vez
            # de romperse en el primer paso. Degradar, nunca bloquear.
            return overlay
        Vocab = self.env['visar.agent.vocabulario'].sudo()
        for fila in Vocab.search_read([], ['paso', 'opcion', 'palabras']):
            clave = (fila['paso'], fila['opcion'])
            overlay[clave] = self._visar_vocabulario_lineas(fila['palabras'])
        return overlay

    @api.model
    def _visar_vocabulario(self, overlay, paso, clave):
        """Las palabras del CLIENTE para esa opcion. **Manda Odoo si hay fila.**

        Hasta el 29-sep-2026 esto SUMABA: codigo + pantalla, y no habia forma de
        quitar una palabra del codigo. La razon era buena -el codigo es lo que
        afirman las pruebas y lo que sirve en una base nueva- pero el precio se
        veia en produccion: los diccionarios de fabrica eran invisibles desde
        Odoo y la pantalla llevaba meses **con cero filas**, porque lo unico que
        ofrecia era anadir a ciegas sobre una lista que no se podia leer.

        Ahora la fila es la verdad y el codigo es el suelo recuperable:

          * hay fila activa -> mandan sus palabras, y solo esas;
          * no hay fila (o esta archivada) -> mandan las del codigo.

        Que el codigo siga siendo recuperable es lo que hace esto reversible:
        `palabras_originales` lo ensena al lado y el boton «Restaurar valores
        originales» lo devuelve. Una ranura nueva que un desarrollador anada al
        codigo tambien sigue funcionando antes de sembrarse.

        La deduplicacion es la del runtime (sin acentos, en minusculas): repetir
        una pista no es inocuo, suma un punto de mas en `classify._scores`.
        """
        if overlay and (paso, clave) in overlay:
            crudas = overlay[(paso, clave)]
        else:
            crudas = self._visar_vocabulario_originales(paso, clave)
        palabras = []
        vistas = set()
        for palabra in crudas:
            limpia = _visar_vocab_norm(palabra)
            if limpia and limpia not in vistas:
                vistas.add(limpia)
                palabras.append(palabra)
        return palabras

    @api.model
    def _visar_vocabulario_lugares(self, overlay):
        """Los lugares que se MIDEN, con el vocabulario ya ampliado.

        Sale de las mismas palabras que el paso `cobertura`, y eso importa: si
        un consultor le ensena "azotea" a Exterior, los pasos que miden tienen
        que saber igual que "la azotea son 30 metros" no contesta los metros de
        la CASA. Ver `_VISAR_LUGARES_QUE_MIDEN`.
        """
        return {clave: self._visar_vocabulario(overlay, 'cobertura', clave)
                for clave in _VISAR_LUGARES_QUE_MIDEN}

    @api.model
    def _visar_cobertura_oferta(self):
        """{zona: {pregunta, solo, tambien}} para el paso de cobertura."""
        params = self.env['ir.config_parameter'].sudo()
        return {
            'interior': {
                'pregunta': (params.get_param(COBERTURA_OFERTA_PARAM % 'interior')
                             or '').strip() or COBERTURA_OFERTA_DEFAULT['interior'],
                'solo': _('Solo interior'),
                'tambien': _('También el exterior'),
            },
            'exterior': {
                'pregunta': (params.get_param(COBERTURA_OFERTA_PARAM % 'exterior')
                             or '').strip() or COBERTURA_OFERTA_DEFAULT['exterior'],
                'solo': _('Solo exterior'),
                'tambien': _('También el interior'),
            },
        }

    def _visar_wizard_step_options(self, booking, step_key):
        """Opciones VÁLIDAS del paso dado, serializables."""
        booking = booking or {}
        selections = booking.get('selections') or {}
        # El vocabulario del cliente que anadio un consultor, una sola vez para
        # todo el paso. Ver `visar.agent.vocabulario`.
        vocab = self._visar_vocabulario_overlay()

        if step_key == VISAR_STEP_SERVICES:
            filas = [{
                'value': group.id,
                'label': group._visar_wizard_label(),
                'description': group.wizard_help or '',
                # Ver `_VISAR_GRUPO_KEYWORDS`: nadie pide "Fumigación",
                # pide que le quiten las termitas.
                'keywords': self._visar_vocabulario(
                    vocab, VISAR_STEP_SERVICES, group.code or ''),
            } for group in self._visar_wizard_groups()]
            # Ver `VISAR_SERVICIO_COMBO`. Solo si se ofrecen los dos grupos
            # que junta: con uno solo sería la misma fila dos veces.
            if self._visar_wizard_combo_groups():
                filas.append({
                    'value': VISAR_SERVICIO_COMBO,
                    'label': _('Combo de fumigación y áreas verdes'),
                    'description': '',
                    'keywords': self._visar_vocabulario(
                        vocab, VISAR_STEP_SERVICES, VISAR_SERVICIO_COMBO),
                    'keywords_directas': list(_VISAR_COMBO_KEYWORDS_DIRECTAS),
                    # La etiqueta NO puntúa. Nombra a las otras dos filas, y
                    # con ella "fumigación" a secas elegiría también el combo.
                    # Quien la copie de la pantalla nombra los dos servicios,
                    # que es el mismo resultado.
                    'solo_sinonimos': True,
                })
            # Ver `VISAR_SERVICIO_VALORACION`. Solo si hay qué vender: sin
            # producto o sin tipo de cita de valoración la fila llevaría a un
            # paso que no puede cerrar. Va la ÚLTIMA, detrás de las que se ven,
            # para que una posición escrita ("la tercera") caiga en lo pintado.
            if self._visar_wizard_valuation_items():
                filas.append({
                    'value': VISAR_SERVICIO_VALORACION,
                    'label': _('Visita de valoración técnica'),
                    'description': _('Un técnico revisa en sitio y te pasamos '
                                     'la propuesta'),
                    'keywords': self._visar_vocabulario(
                        vocab, VISAR_STEP_SERVICES, VISAR_SERVICIO_VALORACION),
                    # Se CONTESTA pero no se DICE (Visar, 9-oct-2026).
                    'oculta': True,
                    # Solo la eligen sus PALABRAS, no la etiqueta. Con la
                    # etiqueta puntuando, *"programar una visita"* casaba
                    # "Visita" y saltaba el menú directo al aviso de valoración
                    # (chat real del 23-nov-2026). Quien pide una visita sin
                    # decir de qué tiene que ver los servicios; la valoración
                    # queda para quien la nombra y para los cortes (plagas
                    # especiales, superficies fuera del tabulador).
                    'solo_sinonimos': True,
                })
            return {
                'step': step_key, 'kind': 'multi', 'answer_key': 'group_ids',
                'title': _('¿Qué servicio necesitas?'),
                # "Selecciona" y "da click" son de cuando estos pasos se
                # pintaban como listas de WhatsApp. Se contestan escribiendo
                # desde ago-2026, y sin numeros desde sep-2026: la pista tiene
                # que decirse como se dice hablando. Estas opciones NO las usa
                # el wizard web -tiene sus propias plantillas-, asi que aqui no
                # hay dos canales que contentar.
                #
                # La segunda frase la pidio Visar el 11-sep-2026: por WhatsApp
                # solo se agenda HOGAR, y quien escribia por su negocio se
                # enteraba al final, despues de contestar medio cuestionario.
                # Es una INVITACION y no un paso: preguntarselo a todos cuesta
                # una pregunta a los clientes de casa, que son casi todos.
                'hint': _('Puedes decirme varios. Y por aquí agendamos '
                          'servicios para casa: si es para tu negocio, dímelo '
                          'y te canalizo con nuestro equipo.'),
                'options': filas,
            }

        if step_key == 'motivo':
            return {
                'step': step_key, 'kind': 'single', 'answer_key': 'motivo',
                'title': _('¿Es preventivo o correctivo?'),
                # `keywords` es el vocabulario del CLIENTE, y aquí importa más
                # que en ningún otro paso: nadie llega diciendo "correctivo",
                # llega diciendo que tiene alacranes en la cocina. Eso YA es la
                # respuesta, y volver a preguntarla suena a no haber escuchado
                # —lo que salió del recorrido del 3-sep—. Con esto, el agente
                # puede darla por contestada al entregar la conversación
                # (`agent._autopiloto`), y quien lo escriba a mano en el paso
                # también acierta.
                'options': [
                    {'value': 'preventivo', 'label': _('Preventivo'),
                     'description': _('Quiero evitar que aparezcan'),
                     'keywords': self._visar_vocabulario(
                         vocab, 'motivo', 'preventivo')},
                    {'value': 'correctivo', 'label': _('Correctivo'),
                     'description': _('Ya tengo el problema'),
                     'keywords': self._visar_vocabulario(
                         vocab, 'motivo', 'correctivo')},
                ],
            }

        if step_key == 'plagas':
            # El juego de opciones DEPENDE del motivo: los cortes a valoración
            # (termitas, chinches, "no sé") solo existen en la rama correctiva.
            correctivo = selections.get('motivo') == 'correctivo'
            # Todas las opciones publican `keywords`, aunque el código traiga
            # la lista vacía: es la ranura por la que un consultor le enseña una
            # palabra al paso sin desplegar. Ver `visar.agent.vocabulario`.
            def palabras(clave):
                return self._visar_vocabulario(vocab, 'plagas', clave)

            # Las plagas son el catálogo `visar.plaga`: las mismas que se
            # eligen en la columna «Plagas» de los add-ons de un producto.
            catalogo = self.env['visar.plaga']._visar_ofrecidas()
            options = [
                {'value': plaga.code, 'label': plaga.name,
                 'description': plaga.description or '',
                 'keywords': palabras(plaga.code)}
                for plaga in catalogo
            ]
            if not correctivo:
                options.append({
                    'value': 'proteccion_general',
                    'label': _('Protección general'),
                    'description': self._visar_proteccion_general_descripcion(catalogo),
                    'keywords': palabras('proteccion_general'),
                })
            else:
                options += [
                    {'value': 'termitas', 'label': _('Termitas'),
                     'description': _('Madera dañada, polvo fino, túneles de lodo'),
                     'is_valuation': True,
                     'keywords': palabras('termitas')},
                    {'value': 'chinches', 'label': _('Chinches de cama'),
                     'description': _('Picaduras en hilera, manchas en sábanas'),
                     'is_valuation': True,
                     'keywords': palabras('chinches')},
                    # Corta a proposito: la fila de WhatsApp son 24 caracteres
                    # y "No estoy seguro de qué es" llegaba como "No estoy
                    # seguro de qu…". Lo que hay que entender cabe en dos
                    # palabras. Sus palabras, en `_VISAR_PLAGAS_KEYWORDS`.
                    {'value': 'no_se', 'label': _('No estoy seguro'),
                     'description': '', 'is_valuation': True,
                     'keywords': palabras('no_se')},
                ]
            return {
                'step': step_key, 'kind': 'multi', 'answer_key': 'servicio_plaga',
                'title': (_('¿Qué estás viendo en casa?') if correctivo
                          else _('¿Contra qué te gustaría protegerte?')),
                # En correctivo el cliente reporta lo que TIENE, y puede tener
                # varias cosas. En preventivo elige contra qué protegerse, y
                # "Protección general" ya cubre las tres: pedirle que marque
                # varias es empujarlo a la respuesta larga de la corta.
                'hint': (_('Puedes decirme varias.') if correctivo
                         else _('Dime la que más se parezca a lo que quieres '
                                'evitar.')),
                'options': options,
            }

        if step_key == 'cobertura':
            return {
                'step': step_key, 'kind': 'single', 'answer_key': 'cobertura',
                'title': _('¿Dónde fumigamos?'),
                # Se recomienda "ambos" sin dar razones de precio. Decía que
                # de 1 a 50 m² el exterior no costaba más: era un dato del
                # tabulador escrito a mano, y Visar pidió que todo lo que sea
                # precio salga de Odoo (14-oct-2026).
                'hint': _('Te recomendamos fumigar tanto interior como '
                          'exterior.'),
                # `keywords` es el vocabulario del CLIENTE, que casi nunca es
                # el de la etiqueta. Vive aqui y no en el runtime por lo de
                # siempre: es copy de negocio y lo edita un consultor.
                #
                # "Ambos" lo necesita mas que ninguno. Es un paso de PRECIO y la
                # forma mas comun de contestarlo -"las dos"- no se parecia en
                # nada a la etiqueta: el cliente escribia bien y el sistema le
                # repreguntaba. Las frases de varias palabras se comparan
                # enteras, asi que "las dos" no se confunde con un "dos" suelto.
                'options': [
                    {'value': clave, 'label': etiqueta, 'description': '',
                     'keywords': self._visar_vocabulario(
                         vocab, 'cobertura', clave)}
                    for clave, etiqueta in (('interior', _('Interior')),
                                            ('exterior', _('Exterior')),
                                            ('ambos', _('Ambos')))
                ],
                # Solo para el agente de WhatsApp: cuando el cliente ya dijo
                # donde esta la plaga, la pregunta es si suma la otra zona. La
                # web la ignora.
                'oferta': self._visar_cobertura_oferta(),
            }

        if step_key.startswith('group_'):
            group = self.env['visar.service.group'].sudo().browse(
                self._visar_wizard_id_list(step_key[len('group_'):])).exists()
            return {
                'step': step_key, 'kind': 'multi', 'answer_key': 'dimension_ids',
                'title': (_('¿Qué necesitas de %s?') % group._visar_wizard_label()
                          if group else _('¿Qué necesitas?')),
                'hint': _('Puedes decirme varios.'),
                'options': [{
                    'value': dim.id,
                    'label': dim._visar_wizard_label(),
                    'description': '',
                } for dim in group.dimension_ids.filtered('active')],
            }

        if step_key in ('dimensiones', 'interior'):
            measure = 'direct' if step_key == 'dimensiones' else 'interior'
            # `interior` mide la CASA; `dimensiones` mide lo que toque el
            # servicio (un jardín, por ejemplo), asi que no pueden preguntar lo
            # mismo. "¿De qué tamaño es el área?" a secas dejaba al cliente
            # eligiendo un tramo sin saber si contaba el terreno.
            interior = step_key == 'interior'
            payload = {
                'step': step_key, 'kind': 'measure', 'answer_key': None,
                'title': (_('¿De qué tamaño es la construcción?') if interior
                          else _('¿De qué tamaño es el área?')),
                'sections': self._visar_wizard_measure_sections(selections, measure),
                'options': [],
            }
            if interior:
                # QUÉ lugar mide este paso, y con qué palabras lo nombra el
                # cliente. Solo lo usa quien llega con medidas ya dichas (el
                # agente de WhatsApp): le deja saber que "el patio son 27
                # metros" no contesta los metros de la CASA. Ver
                # `_VISAR_LUGARES_KEYWORDS`.
                payload['mide_lugar'] = 'interior'
                payload['lugares'] = self._visar_vocabulario_lugares(vocab)
            if interior:
                # La segunda frase es la misma que dice el agente en la ruta de
                # informacion (prompt, 11-sep-2026). Faltaba AQUI, y Visar la
                # echo de menos el 14-sep: quien entra por "agendar" oye los
                # metros del cuestionario, no los del modelo, y sin esa frase no
                # sabe que "no se" tiene salida. Es la pregunta donde mas gente
                # abandona.
                payload['hint'] = _('Son los metros construidos de tu casa, no '
                                    'los del terreno. Si no lo sabes, no hay '
                                    'problema: avísame y te ayudo a calcularlo '
                                    'en un momento.')
                # El paso interior admite dos caminos, y el segundo evita que el
                # cliente que no sabe sus m² se caiga del flujo.
                payload['mode_key'] = 'interior_mode'
                payload['modes'] = [
                    {'value': 'sabe', 'label': _('Sé mis metros cuadrados')},
                    {'value': 'estima', 'label': _('Prefiero estimarlos')},
                ]
                # `pregunta`: como se le pregunta ESA pieza al cliente, de una
                # en una y en este orden -el mismo que sigue el agente en la
                # ruta de informacion-. Antes el chat preguntaba solo las
                # recamaras y mencionaba el resto en una linea opcional, asi que
                # casi nadie las daba y la casa se estimaba con un solo dato.
                # El web no usa esta clave: tiene su formulario.
                payload['estimate_fields'] = [
                    {'name': 'rec', 'label': _('Recámaras'), 'required': True,
                     'pregunta': _('¿Cuántas recámaras tiene tu casa?')},
                    {'name': 'ban', 'label': _('Baños'), 'required': False,
                     'pregunta': _('¿Cuántos baños completos tiene?')},
                    {'name': 'niv', 'label': _('Niveles'), 'required': False,
                     'pregunta': _('¿Cuántos pisos o niveles tiene?')},
                    {'name': 'gar', 'label': _('Cajones de garage'), 'required': False,
                     'pregunta': _('¿Cuántos cajones de cochera tiene?')},
                    {'name': 'predio', 'label': _('Terreno (m²)'), 'required': False,
                     'pregunta': _('¿Sabes cuántos metros mide el terreno o '
                                   'predio? Si no lo sabes, no pasa nada.')},
                ]
            return payload

        if step_key == 'exterior':
            bands = self.env['visar.measure.band'].sudo()._visar_exterior_bands()
            return {
                'step': step_key, 'kind': 'single', 'answer_key': 'band_id',
                'title': _('¿De qué tamaño es tu jardín o exterior?'),
                # La otra mitad de `mide_lugar`: este paso mide el exterior, y
                # "como 190 metros" (la casa) no lo contesta. Ver el paso
                # `interior` y `_VISAR_LUGARES_KEYWORDS`.
                'mide_lugar': 'exterior',
                'lugares': self._visar_vocabulario_lugares(vocab),
                # `m2_min`/`m2_max` viajan para que el paso se pueda contestar
                # ESCRIBIENDO los metros. Sin ellos, la etiqueta ("101 – 150 m²")
                # no da ni una palabra que clasificar y el unico camino era el
                # numero de la fila. Vacios = esa banda solo se elige por su
                # numero; degradar, nunca bloquear.
                'options': [{
                    'value': band.id,
                    'label': band.name,
                    'description': band.comparative_label or '',
                    'is_valuation': band.is_valuation,
                    # None, NO 0.0, cuando la banda no tiene limites puestos:
                    # un Float vacio de Odoo vale 0.0, y una banda "de 0 a 0 y
                    # sin tope" se tragaria cualquier numero que escriba el
                    # cliente. Se manda solo si de verdad esta configurada.
                    'm2_min': band.m2_min if band._visar_tiene_limites() else None,
                    'm2_max': band.m2_max or None,
                } for band in bands],
            }

        if step_key == VISAR_STEP_VALUATION:
            if not self._visar_wizard_valuation_inline(booking):
                # Canal que corta (el web): sin opciones, como siempre.
                return {'step': step_key, 'kind': 'terminal', 'answer_key': None,
                        'title': '', 'options': []}
            ProductTemplate = self.env['product.template'].sudo()
            zone = self.env['visar.zone'].sudo().browse(
                booking.get('zone_id')).exists()
            price = ProductTemplate._visar_valuation_price(zone or None)
            currency = (zone.pricelist_id.currency_id if zone and zone.pricelist_id
                        else self.env.company.currency_id)
            motivo = _VISAR_VALUATION_REASONS.get(
                selections.get('motivo_valoracion'),
                "lo que nos describes")
            precio = format_amount(self.env, price, currency) if price else None
            pedida = (selections.get('motivo_valoracion')
                      == VISAR_MOTIVO_VALORACION_PEDIDA)
            # El precio va en el titulo y no en la descripcion de la opcion: es lo
            # que el cliente necesita para decidir, y una fila de WhatsApp son 24
            # caracteres. Mismo dato que ensena el aviso del web
            # (`visar_wizard_valuation_notice`), para que los dos canales digan lo
            # mismo.
            if pedida and precio:
                # La pidió él: no hay un "para qué" que explicarle, y lo primero
                # que necesita es la cifra.
                title = _(
                    'La visita de valoración técnica cuesta %(precio)s. El '
                    'técnico revisa en sitio y te pasamos la propuesta. ¿Te la '
                    'agendamos?'
                ) % {'precio': precio}
            elif pedida:
                title = _(
                    'En la visita de valoración técnica el técnico revisa en '
                    'sitio y te pasamos la propuesta. ¿Te la agendamos?')
            elif precio:
                title = _(
                    'Para %(motivo)s necesitamos una visita de valoración '
                    'técnica (%(precio)s). El técnico revisa en sitio y te '
                    'pasamos la propuesta. ¿Te la agendamos?'
                ) % {'motivo': motivo, 'precio': precio}
            else:
                title = _(
                    'Para %(motivo)s necesitamos una visita de valoración '
                    'técnica. El técnico revisa en sitio y te pasamos la '
                    'propuesta. ¿Te la agendamos?'
                ) % {'motivo': motivo}
            return {
                'step': step_key, 'kind': 'single', 'answer_key': 'valuation_ack',
                'title': title,
                'options': [{
                    'value': 'continuar',
                    'label': _('Sí, agendar'),
                    'description': _('Elegir día y hora'),
                    'keywords': self._visar_vocabulario(
                        vocab, VISAR_STEP_VALUATION, 'continuar'),
                }],
            }

        if step_key == VISAR_STEP_ADDRESS:
            # Con la resolución dirección → CP encendida, el canal puede dejar
            # de PEDIR el código postal: lo propone él y el cliente lo confirma.
            # El CP sigue siendo obligatorio en la respuesta que llega a
            # `_visar_wizard_answer_address`; lo que cambia es quién lo aporta.
            cp_lookup = self.env['visar.zone.cp'].sudo()._visar_address_cp_enabled()
            return {
                'step': step_key, 'kind': 'text', 'answer_key': None,
                'title': _('¿A qué dirección vamos?'),
                'options': [],
                'cp_lookup': cp_lookup,
                'fields': [
                    {'name': 'street', 'label': _('Calle'), 'required': True},
                    {'name': 'ext_num', 'label': _('Número exterior'), 'required': True},
                    {'name': 'int_num', 'label': _('Número interior'), 'required': False},
                    {'name': 'neighborhood', 'label': _('Colonia'), 'required': True},
                    {'name': 'zip', 'label': _('Código postal'),
                     'required': not cp_lookup},
                ],
            }

        if step_key == VISAR_STEP_NAME:
            # `free_text` = una sola respuesta escrita, sin opciones. Se distingue
            # de `text` (la dirección) porque aquella son VARIOS campos y el canal
            # tiene que guiarlos uno por uno.
            return {
                'step': step_key, 'kind': 'free_text', 'answer_key': 'nombre',
                # Directo (15-oct-2026): "¿A nombre de quién…?" se leía como
                # pedir la dirección y llegaban calles por nombre.
                'title': _('¿Me compartes tu nombre completo?'),
                # Sin `placeholder`: llevaba un nombre de ejemplo y Visar pidió
                # quitar los ejemplos del agendado por chat (14-oct-2026).
                'options': [],
            }

        if step_key == VISAR_STEP_EXTRAS:
            return {
                'step': step_key, 'kind': 'multi', 'answer_key': 'extra_ids',
                # Mismos textos que el paso de la cita web (pedido de Visar,
                # 6-oct-2026). Sin `hint` el canal pone su respaldo ("Puedes
                # decirme varias.").
                # Con cifra, la pregunta EMPIEZA por el precio del servicio
                # (20-oct-2026); el `hint` de debajo sigue siendo la oferta.
                'title': (self._visar_wizard_extras_intro(booking)
                          or _('Productos adicionales recomendados')),
                'hint': _('Te sugerimos agregar estos productos para '
                          'complementar el servicio.'),
                # El `hint` no vuelve a ser "Si no quieres agregar nada, dime
                # que no y seguimos" (quitado el 10-sep-2026): eso es instruccion
                # de maquina, y Visar pidio ofrecer solo lo que se agrega.
                'options': [{
                    'value': offer['product_id'],
                    'label': offer.get('name') or '',
                    'description': self._visar_wizard_extra_description(offer),
                    'quantity': offer.get('quantity'),
                    'unit_price': offer.get('unit_price'),
                    'subtotal': offer.get('subtotal'),
                } for offer in self._visar_wizard_extras_offers(booking)] + [{
                    # La salida explicita. Ver `VISAR_EXTRAS_NONE`: es la misma
                    # correccion que ya se le hizo al paso de poliza, que tambien
                    # se quedaba sin respuesta valida en el chat.
                    'value': VISAR_EXTRAS_NONE,
                    'label': _('No, gracias'),
                    'description': _('Seguir sin agregar nada'),
                    # Se CONTESTA pero no se DICE. La fila tiene que seguir aqui:
                    # es la que el canal reconoce como salida, y sin ella "no"
                    # no tendria respuesta valida -el bucle que obligo a
                    # anadirla-. Lo unico que pidio Visar es no pintarla.
                    'oculta': True,
                    # Y CUAL es la salida lo dice Odoo, no el canal. Ver el
                    # paso de poliza: el runtime la reconocia corriendo un
                    # detector de negativos sobre la ETIQUETA, y eso ataba el
                    # copy de negocio al codigo del runtime.
                    'salida': True,
                    'keywords': self._visar_vocabulario(
                        vocab, VISAR_STEP_EXTRAS, 'no_gracias'),
                }],
            }

        if step_key == VISAR_STEP_POLIZA:
            ofertas = self._visar_wizard_poliza_offers(booking)
            nombres = [o.get('name') or '' for o in ofertas]
            options = [{
                'value': offer['plan_id'],
                'label': self._visar_wizard_poliza_label(offer, nombres),
                'description': self._visar_wizard_poliza_description(offer),
                # Recurrente y "lo que se paga hoy" van SEPARADOS: meter los
                # add-ons en el "al mes" infla un precio que no se va a cobrar
                # en el mes 3 (fue un bug real del primer corte del paso).
                'period_total': offer['period_total'],
                'upfront_total': offer['upfront_total'],
                'saving': offer['saving'],
            } for offer in ofertas]
            # Sin esta opcion el paso no tenia salida en el chat: el web deja
            # seguir sin elegir, pero en WhatsApp un menu de un solo sentido es
            # una pregunta sin respuesta valida. El cliente se quedaba atrapado
            # justo antes del horario.
            options.append({
                'value': VISAR_POLIZA_NONE,
                # Visar, 11-sep-2026: el cliente tiene que leer QUE pierde si
                # no contrata poliza, y "No, gracias" no lo dice. La fila ya no
                # es un "no": es la otra cosa que puede comprar.
                #
                # Y por eso viaja `salida`. El canal reconocia esta fila
                # corriendo un detector de NEGATIVOS sobre su etiqueta, asi que
                # renombrarla a secas dejaba el paso sin forma de decir que no
                # -el mismo bucle que obligo a crear la fila-. Con la bandera,
                # el copy se edita aqui sin tocar el runtime.
                'label': _('Un solo servicio'),
                # La segunda frase es la misma de la cita web (6-oct-2026). Desde
                # el 5-nov-2026 empieza por el PRECIO: las suscripciones decían
                # cuánto ahorran frente a algo que el cliente nunca veía si no
                # hubo productos adicionales que ofrecer antes.
                'description': ' · '.join(p for p in (
                    self._visar_wizard_contado_label(booking),
                    _('Pago único, no incluye visitas de refuerzo '
                      'ni garantía. En caso de que se requieran '
                      'visitas extras, se cobrarán por separado.')) if p),
                'salida': True,
                # Vacío en el código, y esa es la gracia: `extras` necesitó un
                # despliegue para aprender "nel" y esta fila puede aprenderlo
                # desde Odoo. Ver `_VISAR_POLIZA_KEYWORDS`.
                'keywords': self._visar_vocabulario(
                    vocab, VISAR_STEP_POLIZA, 'no_gracias'),
            })
            return {
                'step': step_key, 'kind': 'single', 'answer_key': 'plan_id',
                'title': _('¿Te interesa contratarlo como suscripción?'),
                # Qué ES una póliza, en una línea. Sin esto, cada opción tenía
                # que explicarse a sí misma y la pregunta llegaba como un muro
                # de cifras: el cliente leía cuatro precios sin saber todavía
                # qué se le está ofreciendo.
                'hint': _('Con suscripción el técnico regresa cada periodo sin que '
                          'tengas que agendarlo, y el servicio te sale más '
                          'barato.'),
                'options': options,
            }

        return {'step': step_key, 'kind': 'terminal', 'answer_key': None,
                'title': '', 'options': []}
