"""Readable failure sentences for the chat UI.

The technical code and diagnostics stay in the error code, the logs and the
interaction record; the person reading the chat gets one sentence in their
language. Budget and quota refusals are not mapped here: they keep their
measured values (D5); the refusals of the on-demand owned server's starter are
written here with their measured values.
"""

import functools
import inspect
import re
from collections.abc import Callable, Mapping
from typing import Literal, TypeVar

from packages.addressing import addressed

_Sentence = TypeVar("_Sentence", bound=Callable[..., object])


def _in_register(function: _Sentence) -> _Sentence:
    """The sentence in the register of the conversation (packages.addressing):
    every table here is written in the polite form, read in the familiar one
    by a person who writes so (class C13, staging -145)."""
    signature = inspect.signature(function)

    @functools.wraps(function)
    def wrapper(*args: object, **kwargs: object) -> object:
        result = function(*args, **kwargs)
        if not isinstance(result, str):
            return result
        language = signature.bind(*args, **kwargs).arguments.get("language")
        return addressed(result, language) if isinstance(language, str) else result

    return wrapper  # type: ignore[return-value]


PROVIDER_FAILURES = frozenset(
    {
        "provider_error",
        "empty_completion",
        "empty_content_after_retry",
        "incomplete_provider_answer",
        "malformed_tool_call",
        "promise_only_final_answer",
        "request_size_exceeded",
        "timeout",
    }
)

_INTERRUPTED = {
    "fr": "La réponse a été interrompue avant la fin par le service du modèle. Réessayez dans un instant.",
    "en": "The model service stopped before the answer was complete. Please try again in a moment.",
    "de": "Der Modelldienst hat die Antwort vor dem Ende abgebrochen. Bitte versuchen Sie es gleich noch einmal.",
    "es": "El servicio del modelo se detuvo antes de terminar la respuesta. Inténtelo de nuevo en un momento.",
    "it": "Il servizio del modello si è interrotto prima di completare la risposta. Riprova tra un momento.",
}
_TOO_LONG = {
    "fr": "La réponse a pris trop de temps et a été arrêtée. Réessayez, ou découpez la demande en étapes plus courtes.",
    "en": "The answer took too long and was stopped. Try again, or split the request into shorter steps.",
    "de": "Die Antwort hat zu lange gedauert und wurde gestoppt. Versuchen Sie es erneut oder teilen Sie die Anfrage in kürzere Schritte auf.",
    "es": "La respuesta tardó demasiado y se detuvo. Inténtelo de nuevo o divida la solicitud en pasos más cortos.",
    "it": "La risposta ha richiesto troppo tempo ed è stata interrotta. Riprova o dividi la richiesta in passaggi più brevi.",
}
# A turn cut by a time limit (services/orchestrator/time_cut.py): the answer
# written so far, then one of these sentences; never only steps or a code.
_CUT_PARTIAL = {
    "fr": "La réponse a été coupée ici par la limite de temps ({limit} s) avant d'être terminée.",
    "en": "The answer was cut here by the time limit ({limit} s) before it was finished.",
    "de": "Die Antwort wurde hier durch das Zeitlimit ({limit} s) abgebrochen, bevor sie fertig war.",
    "es": "La respuesta se cortó aquí por el límite de tiempo ({limit} s) antes de terminarse.",
    "it": "La risposta è stata interrotta qui dal limite di tempo ({limit} s) prima di essere finita.",
}
# The answer was written in full, but its checks ran into the limit.
_CUT_UNCHECKED = {
    "fr": "La limite de temps ({limit} s) a été atteinte avant que cette réponse ait pu être vérifiée.",
    "en": "The time limit ({limit} s) was reached before this answer could be checked.",
    "de": "Das Zeitlimit ({limit} s) wurde erreicht, bevor diese Antwort geprüft werden konnte.",
    "es": "Se alcanzó el límite de tiempo ({limit} s) antes de poder comprobar esta respuesta.",
    "it": "Il limite di tempo ({limit} s) è stato raggiunto prima che questa risposta potesse essere verificata.",
}
# Nothing was written on the owned (private) server.
_OWNED_TOO_SLOW = {
    "fr": "Le modèle privé n'a pas pu répondre dans la limite de temps ({limit} s). Posez une question plus courte ou plus précise, ou renvoyez-la.",
    "en": "The private model could not answer within the time limit ({limit} s). Ask a shorter or more precise question, or send it again.",
    "de": "Das private Modell konnte nicht innerhalb des Zeitlimits ({limit} s) antworten. Stellen Sie eine kürzere oder genauere Frage, oder senden Sie sie erneut.",
    "es": "El modelo privado no pudo responder dentro del límite de tiempo ({limit} s). Haga una pregunta más corta o más precisa, o vuelva a enviarla.",
    "it": "Il modello privato non è riuscito a rispondere entro il limite di tempo ({limit} s). Fai una domanda più breve o più precisa, oppure inviala di nuovo.",
}


@_in_register
def time_cut_sentence(
    language: str, *, written: bool, finished: bool, owned: bool, limit: float
) -> str:
    """The one sentence that closes a turn cut by a time limit."""
    if written:
        labels = _CUT_UNCHECKED if finished else _CUT_PARTIAL
    elif owned:
        labels = _OWNED_TOO_SLOW
    else:
        labels = _TOO_LONG
    return labels.get(language, labels["en"]).format(limit=f"{limit:.0f}")


# Any other failure of a chat answer: the person reads one sentence in their
# language; the exception, timings and costs stay in the logs and the record
# (staging 2026-11-16: an English diagnostic with the exception name, elapsed
# time and reserved cost was shown inside a French conversation).
_UNEXPECTED = {
    "fr": "La réponse n'a pas pu aboutir à cause d'une erreur inattendue. Réessayez dans un instant.",
    "en": "The answer could not be completed because of an unexpected error. Please try again in a moment.",
    "de": "Die Antwort konnte wegen eines unerwarteten Fehlers nicht abgeschlossen werden. Bitte versuchen Sie es gleich noch einmal.",
    "es": "La respuesta no pudo completarse por un error inesperado. Inténtelo de nuevo en un momento.",
    "it": "La risposta non è stata completata a causa di un errore imprevisto. Riprova tra un momento.",
}


@_in_register
def unexpected_failure(language: str) -> str:
    """The chat UI's sentence for a failure that is no limit, deadline or refusal."""
    return _UNEXPECTED.get(language, _UNEXPECTED["en"])


_OWNED_STARTING = {
    "fr": "Le serveur privé démarre (environ {wait}). Votre message n'a été envoyé nulle part ailleurs. Renvoyez-le dans un instant.",
    "en": "The private server is starting (about {wait}). Your message was not sent anywhere else. Send it again in a moment.",
    "de": "Der private Server startet (etwa {wait}). Ihre Nachricht wurde nirgendwo anders hin gesendet. Senden Sie sie gleich noch einmal.",
    "es": "El servidor privado se está iniciando (unos {wait}). Su mensaje no se ha enviado a ningún otro sitio. Vuelva a enviarlo en un momento.",
    "it": "Il server privato si sta avviando (circa {wait}). Il messaggio non è stato inviato altrove. Invialo di nuovo tra un momento.",
}
# The chat waited for the start (owned_wait.py) and the server is still not ready: the
# person reads how long it waited, that the start goes on, and what to do.
_OWNED_NOT_READY = {
    "fr": "Le serveur privé n'est toujours pas prêt après {waited} d'attente ; son démarrage continue. Votre message n'a été envoyé nulle part ailleurs. Renvoyez-le dans quelques minutes.",
    "en": "The private server is still not ready after a {waited} wait; it is still starting. Your message was not sent anywhere else. Send it again in a few minutes.",
    "de": "Der private Server ist nach {waited} Wartezeit noch nicht bereit; er startet weiter. Ihre Nachricht wurde nirgendwo anders hin gesendet. Senden Sie sie in ein paar Minuten noch einmal.",
    "es": "El servidor privado aún no está listo tras {waited} de espera; sigue iniciándose. Su mensaje no se ha enviado a ningún otro sitio. Vuelva a enviarlo dentro de unos minutos.",
    "it": "Il server privato non è ancora pronto dopo {waited} di attesa; l'avvio continua. Il messaggio non è stato inviato altrove. Invialo di nuovo tra qualche minuto.",
}
_OWNED_BUDGET = {
    "fr": "Le mode strict n'utilise que le serveur privé, et sa limite est atteinte : {used} sur {limit} {period}. Votre message n'a été envoyé nulle part ailleurs.",
    "en": "Strict mode runs only on the private server, and its limit is reached: {used} of {limit} {period}. Your message was not sent anywhere else.",
    "de": "Der strikte Modus nutzt nur den privaten Server, und dessen Grenze ist erreicht: {used} von {limit} {period}. Ihre Nachricht wurde nirgendwo anders hin gesendet.",
    "es": "El modo estricto solo usa el servidor privado y se ha alcanzado su límite: {used} de {limit} {period}. Su mensaje no se ha enviado a ningún otro sitio.",
    "it": "La modalità rigorosa usa solo il server privato e il suo limite è stato raggiunto: {used} su {limit} {period}. Il messaggio non è stato inviato altrove.",
}
_OWNED_START_LIMIT = {
    "fr": "Le serveur privé a déjà été démarré {used} fois dans l'heure (limite {limit}). Votre message n'a été envoyé nulle part ailleurs.",
    "en": "The private server was already started {used} times in the last hour (limit {limit}). Your message was not sent anywhere else.",
    "de": "Der private Server wurde in der letzten Stunde bereits {used}-mal gestartet (Grenze {limit}). Ihre Nachricht wurde nirgendwo anders hin gesendet.",
    "es": "El servidor privado ya se ha iniciado {used} veces en la última hora (límite {limit}). Su mensaje no se ha enviado a ningún otro sitio.",
    "it": "Il server privato è già stato avviato {used} volte nell'ultima ora (limite {limit}). Il messaggio non è stato inviato altrove.",
}
# The start was tried and failed (D5: never "starting" after a failed start). The
# hosting provider is not named on user screens.
_OWNED_UNAVAILABLE = {
    "capacity": {
        "fr": "Le serveur privé ne peut pas démarrer pour le moment : l'hébergeur n'a plus de machine de ce type disponible. Votre message n'a été envoyé nulle part ailleurs. Réessayez plus tard, ou ouvrez une nouvelle conversation en mode Standard si son contenu le permet.",
        "en": "The private server cannot start right now: the hosting provider has no machine of this type available. Your message was not sent anywhere else. Try again later, or open a new conversation in Standard mode if its content allows it.",
        "de": "Der private Server kann gerade nicht starten: Der Hoster hat keine Maschine dieses Typs frei. Ihre Nachricht wurde nirgendwo anders hin gesendet. Versuchen Sie es später erneut oder beginnen Sie ein neues Gespräch im Standardmodus, wenn der Inhalt es erlaubt.",
        "es": "El servidor privado no puede iniciarse ahora: el proveedor de alojamiento no tiene ninguna máquina de este tipo disponible. Su mensaje no se ha enviado a ningún otro sitio. Inténtelo más tarde o abra una nueva conversación en modo Estándar si su contenido lo permite.",
        "it": "Il server privato non può avviarsi ora: il fornitore di hosting non ha macchine di questo tipo disponibili. Il messaggio non è stato inviato altrove. Riprova più tardi, oppure apri una nuova conversazione in modalità Standard se il contenuto lo consente.",
    },
    "start_failed": {
        "fr": "Le serveur privé n'a pas pu démarrer. Votre message n'a été envoyé nulle part ailleurs. Réessayez plus tard, ou ouvrez une nouvelle conversation en mode Standard si son contenu le permet.",
        "en": "The private server could not start. Your message was not sent anywhere else. Try again later, or open a new conversation in Standard mode if its content allows it.",
        "de": "Der private Server konnte nicht starten. Ihre Nachricht wurde nirgendwo anders hin gesendet. Versuchen Sie es später erneut oder beginnen Sie ein neues Gespräch im Standardmodus, wenn der Inhalt es erlaubt.",
        "es": "El servidor privado no pudo iniciarse. Su mensaje no se ha enviado a ningún otro sitio. Inténtelo más tarde o abra una nueva conversación en modo Estándar si su contenido lo permite.",
        "it": "Il server privato non è riuscito ad avviarsi. Il messaggio non è stato inviato altrove. Riprova più tardi, oppure apri una nuova conversazione in modalità Standard se il contenuto lo consente.",
    },
    # An always-on owned server (no starter) does not answer.
    "unreachable": {
        "fr": "Le serveur privé ne répond pas pour le moment. Votre message n'a été envoyé nulle part ailleurs. Réessayez plus tard, ou ouvrez une nouvelle conversation en mode Standard si son contenu le permet.",
        "en": "The private server is not answering right now. Your message was not sent anywhere else. Try again later, or open a new conversation in Standard mode if its content allows it.",
        "de": "Der private Server antwortet gerade nicht. Ihre Nachricht wurde nirgendwo anders hin gesendet. Versuchen Sie es später erneut oder beginnen Sie ein neues Gespräch im Standardmodus, wenn der Inhalt es erlaubt.",
        "es": "El servidor privado no responde en este momento. Su mensaje no se ha enviado a ningún otro sitio. Inténtelo más tarde o abra una nueva conversación en modo Estándar si su contenido lo permite.",
        "it": "Il server privato non risponde in questo momento. Il messaggio non è stato inviato altrove. Riprova più tardi, oppure apri una nuova conversazione in modalità Standard se il contenuto lo consente.",
    },
    # An always-on owned server answers but is not ready yet (it is loading its model).
    "loading": {
        "fr": "Le serveur privé est en train de charger son modèle et n'est pas encore prêt. Votre message n'a été envoyé nulle part ailleurs. Réessayez dans quelques minutes.",
        "en": "The private server is loading its model and is not ready yet. Your message was not sent anywhere else. Try again in a few minutes.",
        "de": "Der private Server lädt gerade sein Modell und ist noch nicht bereit. Ihre Nachricht wurde nirgendwo anders hin gesendet. Versuchen Sie es in ein paar Minuten erneut.",
        "es": "El servidor privado está cargando su modelo y aún no está listo. Su mensaje no se ha enviado a ningún otro sitio. Inténtelo dentro de unos minutos.",
        "it": "Il server privato sta caricando il suo modello e non è ancora pronto. Il messaggio non è stato inviato altrove. Riprova tra qualche minuto.",
    },
    # The starter is configured but does not answer: no start could be asked.
    "starter_unavailable": {
        "fr": "Le serveur privé ne peut pas être démarré pour le moment : son service de démarrage ne répond pas. Votre message n'a été envoyé nulle part ailleurs. Réessayez dans quelques minutes, ou ouvrez une nouvelle conversation en mode Standard si son contenu le permet.",
        "en": "The private server cannot be started right now: its start service does not answer. Your message was not sent anywhere else. Try again in a few minutes, or open a new conversation in Standard mode if its content allows it.",
        "de": "Der private Server kann gerade nicht gestartet werden: Sein Startdienst antwortet nicht. Ihre Nachricht wurde nirgendwo anders hin gesendet. Versuchen Sie es in ein paar Minuten erneut oder beginnen Sie ein neues Gespräch im Standardmodus, wenn der Inhalt es erlaubt.",
        "es": "El servidor privado no puede iniciarse ahora: su servicio de arranque no responde. Su mensaje no se ha enviado a ningún otro sitio. Inténtelo dentro de unos minutos o abra una nueva conversación en modo Estándar si su contenido lo permite.",
        "it": "Il server privato non può essere avviato ora: il suo servizio di avvio non risponde. Il messaggio non è stato inviato altrove. Riprova tra qualche minuto, oppure apri una nuova conversazione in modalità Standard se il contenuto lo consente.",
    },
}
_OWNED_RETRY = {
    "fr": " Réessayez dans environ {wait}.",
    "en": " Try again in about {wait}.",
    "de": " Versuchen Sie es in etwa {wait} erneut.",
    "es": " Vuelva a intentarlo dentro de unos {wait}.",
    "it": " Riprova tra circa {wait}.",
}
_PERIODS = {
    "fr": {"today": "aujourd'hui", "month": "ce mois-ci", "hour": "dans l'heure"},
    "en": {"today": "today", "month": "this month", "hour": "this hour"},
    "de": {"today": "heute", "month": "in diesem Monat", "hour": "in dieser Stunde"},
    "es": {"today": "hoy", "month": "este mes", "hour": "en esta hora"},
    "it": {"today": "oggi", "month": "questo mese", "hour": "in quest'ora"},
}


def _amount(value: object, unit: object) -> str:
    number = float(value) if isinstance(value, (int, float)) else 0.0
    shown = str(int(number)) if number.is_integer() else f"{number:.2f}"
    return shown + {"hours": " h", "EUR": " EUR"}.get(str(unit), "")


@_in_register
def owned_server_sentence(
    code: str, language: str, values: Mapping[str, object]
) -> str | None:
    """The readable sentence of an on-demand owned server answer (starting, or a
    starter refusal with its measured values: D5), else None."""
    from packages.owned_server import (
        BUDGET,
        START_LIMIT,
        STARTING,
        UNAVAILABLE,
        wait_text,
    )

    lang = language if language in _OWNED_STARTING else "en"
    retry = values.get("retry_after")
    wait = (
        wait_text(int(retry)) if isinstance(retry, (int, float)) and retry > 0 else ""
    )
    waited = values.get("waited")
    if code == STARTING and isinstance(waited, (int, float)) and waited > 0:
        return _OWNED_NOT_READY[lang].format(waited=wait_text(int(waited)))
    if code == STARTING:
        return _OWNED_STARTING[lang].format(wait=wait or "2 min")
    if code == UNAVAILABLE:
        reason = values.get("reason")
        labels = _OWNED_UNAVAILABLE.get(
            reason if isinstance(reason, str) else "",
            _OWNED_UNAVAILABLE["start_failed"],
        )
        return labels[lang]
    if code not in (BUDGET, START_LIMIT):
        return None
    labels = _OWNED_BUDGET if code == BUDGET else _OWNED_START_LIMIT
    measured, limit, unit = (values.get(k) for k in ("measured", "limit", "unit"))
    sentence = (
        labels[lang]
        .format(
            used=_amount(measured, unit) if code == BUDGET else _amount(measured, None),
            limit=_amount(limit, unit) if code == BUDGET else _amount(limit, None),
            period=_PERIODS[lang].get(str(values.get("period")), ""),
        )
        .replace(" .", ".")
    )
    return sentence + (_OWNED_RETRY[lang].format(wait=wait) if wait else "")


@_in_register
def ui_failure(
    code: str, language: str, values: Mapping[str, object] | None = None
) -> str | None:
    """One readable sentence for a provider failure, a deadline or an owned server
    answer, else None."""
    owned = owned_server_sentence(code, language, values or {})
    if owned is not None:
        return owned
    if code not in PROVIDER_FAILURES:
        return None
    labels = _TOO_LONG if code == "timeout" else _INTERRUPTED
    return labels.get(language, labels["en"])


# App and drawing turns (the side panel). Every failure of such a turn ends with
# one of these sentences, never with diagnostics; the code stays in the record.
_APP_FAILED = {
    "app": {
        "fr": "Je n'ai pas réussi à créer l'application cette fois-ci. Renvoyez votre message pour réessayer.",
        "en": "I could not create the app this time. Send your message again to retry.",
        "de": "Die App konnte diesmal nicht erstellt werden. Senden Sie Ihre Nachricht erneut, um es noch einmal zu versuchen.",
        "es": "No he podido crear la aplicación esta vez. Envíe de nuevo su mensaje para volver a intentarlo.",
        "it": "Non sono riuscito a creare l'app questa volta. Invia di nuovo il messaggio per riprovare.",
    },
    "drawing": {
        "fr": "Je n'ai pas réussi à faire le dessin cette fois-ci. Renvoyez votre message pour réessayer.",
        "en": "I could not make the drawing this time. Send your message again to retry.",
        "de": "Die Zeichnung konnte diesmal nicht erstellt werden. Senden Sie Ihre Nachricht erneut, um es noch einmal zu versuchen.",
        "es": "No he podido hacer el dibujo esta vez. Envíe de nuevo su mensaje para volver a intentarlo.",
        "it": "Non sono riuscito a fare il disegno questa volta. Invia di nuovo il messaggio per riprovare.",
    },
}
_APP_TOO_LONG = {
    "app": {
        "fr": "L'application a pris trop de temps à écrire et a été arrêtée. Renvoyez votre message pour réessayer, ou demandez une version plus simple.",
        "en": "Writing the app took too long and was stopped. Send your message again to retry, or ask for a simpler version.",
        "de": "Das Schreiben der App hat zu lange gedauert und wurde gestoppt. Senden Sie Ihre Nachricht erneut oder bitten Sie um eine einfachere Version.",
        "es": "Escribir la aplicación tardó demasiado y se detuvo. Envíe de nuevo su mensaje para volver a intentarlo o pida una versión más sencilla.",
        "it": "La scrittura dell'app ha richiesto troppo tempo ed è stata interrotta. Invia di nuovo il messaggio per riprovare o chiedi una versione più semplice.",
    },
    "drawing": {
        "fr": "Le dessin a pris trop de temps et a été arrêté. Renvoyez votre message pour réessayer, ou demandez un dessin plus simple.",
        "en": "The drawing took too long and was stopped. Send your message again to retry, or ask for a simpler drawing.",
        "de": "Die Zeichnung hat zu lange gedauert und wurde gestoppt. Senden Sie Ihre Nachricht erneut oder bitten Sie um eine einfachere Zeichnung.",
        "es": "El dibujo tardó demasiado y se detuvo. Envíe de nuevo su mensaje para volver a intentarlo o pida un dibujo más sencillo.",
        "it": "Il disegno ha richiesto troppo tempo ed è stato interrotto. Invia di nuovo il messaggio per riprovare o chiedi un disegno più semplice.",
    },
}
_UNCHANGED = {
    "fr": "La modification n'a pas pu être appliquée ; la version {version} reste inchangée. Renvoyez votre message pour réessayer.",
    "en": "The change could not be applied; version {version} is unchanged. Send your message again to retry.",
    "de": "Die Änderung konnte nicht übernommen werden; Version {version} bleibt unverändert. Senden Sie Ihre Nachricht erneut, um es noch einmal zu versuchen.",
    "es": "No se pudo aplicar el cambio; la versión {version} no cambia. Envíe de nuevo su mensaje para volver a intentarlo.",
    "it": "Non è stato possibile applicare la modifica; la versione {version} resta invariata. Invia di nuovo il messaggio per riprovare.",
}


# Why the file was not made, said in the failure sentence (owner rule: a change
# that was not applied says its real cause). "checks": every file written failed
# Atlas's checks; "provider": the model service kept failing (app_turn
# retries a transient failure first, TRANSIENT_WAITS).
_APP_CAUSES = {
    "checks": {
        "fr": "le code écrit ne passait pas les vérifications d'Atlas",
        "en": "the code written did not pass Atlas's checks",
        "de": "der geschriebene Code hat die Prüfungen von Atlas nicht bestanden",
        "es": "el código escrito no superó las comprobaciones de Atlas",
        "it": "il codice scritto non ha superato le verifiche di Atlas",
    },
    "provider": {
        "fr": "le service du modèle n'a pas répondu",
        "en": "the model service did not answer",
        "de": "der Modelldienst hat nicht geantwortet",
        "es": "el servicio del modelo no respondió",
        "it": "il servizio del modello non ha risposto",
    },
}


def _with_cause(sentence: str, cause: str) -> str:
    """The cause in brackets at the end of the sentence's first clause."""
    end = min(
        (index for index in (sentence.find("."), sentence.find(";")) if index > 0),
        default=len(sentence),
    )
    head = sentence[:end]
    space = head[len(head.rstrip()) :]
    return f"{head.rstrip()} ({cause}){space}{sentence[end:]}"


@_in_register
def app_failure(
    kind: Literal["app", "drawing"],
    language: str,
    *,
    timeout: bool = False,
    unchanged_version: int | None = None,
    cause: Literal["checks", "provider"] | None = None,
) -> str:
    """One readable sentence ending a failed app or drawing turn, with its cause
    when known and a retry."""
    if unchanged_version is not None:
        sentence = _UNCHANGED.get(language, _UNCHANGED["en"]).format(
            version=unchanged_version
        )
    else:
        labels = (_APP_TOO_LONG if timeout else _APP_FAILED)[kind]
        sentence = labels.get(language, labels["en"])
    if cause is None or (timeout and unchanged_version is None):
        return sentence
    reasons = _APP_CAUSES[cause]
    return _with_cause(sentence, reasons.get(language, reasons["en"]))


# The render check (services/orchestrator/app_render.py) opened the app twice
# and it did not work: said plainly, with what the check saw, never delivered
# as if it worked.
_APP_RENDER = {
    "fr": "J'ai ouvert l'application pour la vérifier et elle ne fonctionnait pas ({reasons}), même après une correction ; je ne vous la donne donc pas.",
    "en": "I opened the app to check it and it did not work ({reasons}), even after one fix, so I am not handing it over.",
    "de": "Ich habe die App zur Prüfung geöffnet und sie funktionierte nicht ({reasons}), auch nicht nach einer Korrektur; deshalb gebe ich sie nicht weiter.",
    "es": "Abrí la aplicación para comprobarla y no funcionaba ({reasons}), ni siquiera tras una corrección, así que no se la entrego.",
    "it": "Ho aperto l'app per verificarla e non funzionava ({reasons}), nemmeno dopo una correzione, quindi non te la consegno.",
}
_APP_RENDER_REASONS = {
    "error": {
        "fr": "elle affichait une erreur",
        "en": "it raised an error",
        "de": "sie meldete einen Fehler",
        "es": "mostraba un error",
        "it": "segnalava un errore",
    },
    "network": {
        "fr": "elle avait besoin de fichiers d'Internet, que l'aperçu bloque",
        "en": "it needed files from the internet, which the preview blocks",
        "de": "sie brauchte Dateien aus dem Internet, die die Vorschau blockiert",
        "es": "necesitaba archivos de internet, que la vista previa bloquea",
        "it": "aveva bisogno di file da Internet, che l'anteprima blocca",
    },
    "blank": {
        "fr": "la page restait vide",
        "en": "the page stayed blank",
        "de": "die Seite blieb leer",
        "es": "la página quedaba en blanco",
        "it": "la pagina restava vuota",
    },
    "controls": {
        "fr": "ses boutons ne réagissaient pas",
        "en": "its buttons did not react",
        "de": "ihre Schaltflächen reagierten nicht",
        "es": "sus botones no respondían",
        "it": "i suoi pulsanti non rispondevano",
    },
    "frozen": {
        "fr": "elle se bloquait",
        "en": "it froze",
        "de": "sie blieb hängen",
        "es": "se quedaba bloqueada",
        "it": "si bloccava",
    },
}
_APP_RENDER_GROUPS = {
    "not_loaded": "frozen",
    "not_responding": "frozen",
    "page_error": "error",
    "control_error": "error",
    "csp_violation": "network",
    "blocked_request": "network",
    "blank_page": "blank",
    "dead_controls": "controls",
}
_RETRY = {
    "fr": "Renvoyez votre message pour réessayer, ou demandez une version plus simple.",
    "en": "Send your message again to retry, or ask for a simpler version.",
    "de": "Senden Sie Ihre Nachricht erneut oder bitten Sie um eine einfachere Version.",
    "es": "Envíe de nuevo su mensaje para volver a intentarlo o pida una versión más sencilla.",
    "it": "Invia di nuovo il messaggio per riprovare o chiedi una versione più semplice.",
}
_UNCHANGED_SHORT = {
    "fr": "La version {version} reste inchangée.",
    "en": "Version {version} is unchanged.",
    "de": "Version {version} bleibt unverändert.",
    "es": "La versión {version} no cambia.",
    "it": "La versione {version} resta invariata.",
}


@_in_register
def app_render_failure(
    language: str, codes: list[str], *, unchanged_version: int | None = None
) -> str:
    """An app that failed the render check twice: what was seen, and a retry."""
    language = language if language in _APP_RENDER else "en"
    groups: list[str] = []
    for code in codes:
        group = _APP_RENDER_GROUPS.get(code, "error")
        if group not in groups:
            groups.append(group)
    reasons = ", ".join(
        _APP_RENDER_REASONS[group][language] for group in (groups or ["error"])[:2]
    )
    parts = [_APP_RENDER[language].format(reasons=reasons)]
    if unchanged_version is not None:
        parts.append(_UNCHANGED_SHORT[language].format(version=unchanged_version))
    parts.append(_RETRY[language])
    return " ".join(parts)


# An app delivered with a defect the render check still saw after its repair
# (app_render.SOFT_CODES): the page works otherwise, and the answer says what
# does not.
_APP_SOFT = {
    "fr": "Attention : en ouvrant l'application pour la vérifier, j'ai constaté ceci : {reasons}.",
    "en": "Note: when I opened the app to check it, {reasons}.",
    "de": "Hinweis: Beim Öffnen der App zur Prüfung habe ich gesehen: {reasons}.",
    "es": "Atención: al abrir la aplicación para comprobarla, vi que {reasons}.",
    "it": "Attenzione: aprendo l'app per verificarla ho visto che {reasons}.",
}
_APP_SOFT_REASONS = {
    "broken_image": {
        "fr": "une image ne s'affiche pas",
        "en": "an image does not show",
        "de": "ein Bild wird nicht angezeigt",
        "es": "una imagen no se muestra",
        "it": "un'immagine non viene mostrata",
    },
    "audio_without_gesture": {
        "fr": "le son est lancé avant votre premier clic, donc le navigateur le coupe",
        "en": "the sound starts before your first click, so the browser keeps it silent",
        "de": "der Ton startet vor Ihrem ersten Klick, daher bleibt er im Browser stumm",
        "es": "el sonido empieza antes de su primer clic, así que el navegador lo silencia",
        "it": "il suono parte prima del tuo primo clic, quindi il browser lo silenzia",
    },
}
_AND = {"fr": " et ", "en": " and ", "de": " und ", "es": " y ", "it": " e "}


@_in_register
def app_soft_defects(language: str, codes: list[str]) -> str:
    """The defects an otherwise working app still has, said with it."""
    language = language if language in _APP_SOFT else "en"
    reasons = [
        _APP_SOFT_REASONS[code][language]
        for code in dict.fromkeys(codes)
        if code in _APP_SOFT_REASONS
    ]
    if not reasons:
        return ""
    return _APP_SOFT[language].format(reasons=_AND[language].join(reasons))


# A follow-up version stored without some features of the version it changed
# (services/orchestrator/app_features.py), after its repair: said, never
# claimed as kept.
_APP_LOST = {
    "fr": "Attention : par rapport à la version {version}, cette version n'a plus {items}.",
    "en": "Note: compared with version {version}, this version no longer has {items}.",
    "de": "Hinweis: Gegenüber Version {version} fehlt in dieser Version {items}.",
    "es": "Atención: respecto a la versión {version}, esta versión ya no tiene {items}.",
    "it": "Attenzione: rispetto alla versione {version}, questa versione non ha più {items}.",
}
_APP_LOST_ITEMS = {
    "picture": {
        "fr": "une partie de ses images intégrées",
        "en": "some of its embedded pictures",
        "de": "einige eingebettete Bilder",
        "es": "parte de sus imágenes integradas",
        "it": "parte delle immagini integrate",
    },
    "sound": {
        "fr": "une partie de ses sons intégrés",
        "en": "some of its embedded sounds",
        "de": "einige eingebettete Töne",
        "es": "parte de sus sonidos integrados",
        "it": "parte dei suoni integrati",
    },
    # A data collection that shrank ("20 → 5").
    "data": {
        "fr": "une partie de ses données (une liste de {name} entrées)",
        "en": "some of its data (a list of {name} entries)",
        "de": "einen Teil ihrer Daten (eine Liste mit {name} Einträgen)",
        "es": "parte de sus datos (una lista de {name} entradas)",
        "it": "parte dei suoi dati (un elenco di {name} voci)",
    },
    "media": {
        "fr": "le fichier « {name} »",
        "en": "the file “{name}”",
        "de": "die Datei „{name}“",
        "es": "el archivo «{name}»",
        "it": "il file «{name}»",
    },
}
_APP_LOST_ABILITIES = {
    "timer": ("son minuteur", "its timer", "den Timer", "su temporizador", "il timer"),
    "animation": (
        "son animation",
        "its animation",
        "die Animation",
        "su animación",
        "l'animazione",
    ),
    "sound": ("son son", "its sound", "den Ton", "su sonido", "il suono"),
    "keyboard": (
        "ses commandes au clavier",
        "its keyboard controls",
        "die Tastatursteuerung",
        "sus controles de teclado",
        "i comandi da tastiera",
    ),
    "touch": (
        "ses commandes tactiles",
        "its touch controls",
        "die Touch-Steuerung",
        "sus controles táctiles",
        "i comandi touch",
    ),
    "drawing": (
        "son dessin",
        "its drawing",
        "die Zeichnung",
        "su dibujo",
        "il disegno",
    ),
    "saving": (
        "sa sauvegarde",
        "its saving",
        "das Speichern",
        "su guardado",
        "il salvataggio",
    ),
    "speech": (
        "sa lecture à voix haute",
        "its speech",
        "die Sprachausgabe",
        "su lectura en voz alta",
        "la lettura ad alta voce",
    ),
    "vibration": (
        "sa vibration",
        "its vibration",
        "die Vibration",
        "su vibración",
        "la vibrazione",
    ),
    "fullscreen": (
        "son plein écran",
        "its full screen mode",
        "den Vollbildmodus",
        "su pantalla completa",
        "lo schermo intero",
    ),
    "drag": (
        "son glisser-déposer",
        "its drag and drop",
        "Drag-and-drop",
        "su arrastrar y soltar",
        "il trascinamento",
    ),
}
_APP_LOST_PARTS = {
    "picture": (
        "ses images",
        "its pictures",
        "die Bilder",
        "sus imágenes",
        "le immagini",
    ),
    "sound element": (
        "son lecteur de son",
        "its sound player",
        "den Audioplayer",
        "su reproductor de sonido",
        "il lettore audio",
    ),
    "video": ("sa vidéo", "its video", "das Video", "su vídeo", "il video"),
    "slider": (
        "son curseur",
        "its slider",
        "den Schieberegler",
        "su control deslizante",
        "il cursore",
    ),
    "list box": (
        "sa liste de choix",
        "its choice list",
        "die Auswahlliste",
        "su lista de opciones",
        "l'elenco di scelta",
    ),
    "text area": (
        "sa zone de texte",
        "its text area",
        "das Textfeld",
        "su área de texto",
        "l'area di testo",
    ),
    "table": ("son tableau", "its table", "die Tabelle", "su tabla", "la tabella"),
}
_LANGUAGE_INDEX = {"fr": 0, "en": 1, "de": 2, "es": 3, "it": 4}
APP_LOST_LISTED = 4


@_in_register
def app_lost_features(
    language: str, version: int, losses: list[tuple[str, str]]
) -> str:
    """The features (kind, name) of version `version` this version no longer has."""
    language = language if language in _APP_LOST else "en"
    index = _LANGUAGE_INDEX[language]
    items: list[str] = []
    # What the person sees first. Element ids and texts are not listed: a
    # version that renames or rewords them may keep everything the person
    # uses (the repair lists them to the model).
    order = ("ability", "part", "data", "picture", "sound", "media")
    ranked = sorted(
        losses, key=lambda loss: order.index(loss[0]) if loss[0] in order else 9
    )
    for kind, name in ranked:
        if kind == "ability" and name in _APP_LOST_ABILITIES:
            item = _APP_LOST_ABILITIES[name][index]
        elif kind == "part" and name in _APP_LOST_PARTS:
            item = _APP_LOST_PARTS[name][index]
        elif kind in _APP_LOST_ITEMS:
            item = _APP_LOST_ITEMS[kind][language].format(name=name)
        else:
            continue
        if item not in items:
            items.append(item)
    if not items:
        return ""
    listed = items[:APP_LOST_LISTED]
    more = len(items) - len(listed)
    text = (
        ", ".join(listed[:-1])
        + (_AND[language] if len(listed) > 1 else "")
        + listed[-1]
    )
    if more:
        text += f" (+{more})"
    return _APP_LOST[language].format(version=version, items=text)


_QUOTA = {
    "fr": "La limite d'applications et de dessins est atteinte (au plus {hourly} nouvelles versions par heure et {stored} conservées). Réessayez plus tard.",
    "en": "The limit for apps and drawings is reached (at most {hourly} new versions per hour and {stored} kept). Try again later.",
    "de": "Das Limit für Apps und Zeichnungen ist erreicht (höchstens {hourly} neue Versionen pro Stunde und {stored} gespeicherte). Versuchen Sie es später erneut.",
    "es": "Se ha alcanzado el límite de aplicaciones y dibujos (como máximo {hourly} versiones nuevas por hora y {stored} conservadas). Inténtelo más tarde.",
    "it": "È stato raggiunto il limite di app e disegni (al massimo {hourly} nuove versioni all'ora e {stored} conservate). Riprova più tardi.",
}


@_in_register
def app_quota(language: str, hourly: int, stored: int) -> str:
    """The storage quota of apps and drawings, with its limits (D5)."""
    return _QUOTA.get(language, _QUOTA["en"]).format(hourly=hourly, stored=stored)


# A tool loop of a chat turn that stopped before its answer could be written.
# The person reads why in their language; the stop summary of the loop (counts,
# limits, reserved cost) goes to the logs only (staging -139, 2026-11-20: the
# summary "Explicit stop: loop_detected. Tools executed: 2; limit 10..." was the
# answer, followed by "an unexpected error").
_STOPPED = {
    "loop": {
        "fr": "Je n'ai pas pu aller au bout de cette réponse : la même recherche revenait sans élément nouveau. Précisez la demande (un nom exact, un aspect particulier) puis renvoyez-la.",
        "en": "I could not finish this answer: the same lookup kept coming back with nothing new. Make the request more precise (an exact name, one aspect) and send it again.",
        "de": "Ich konnte diese Antwort nicht abschließen: Dieselbe Suche brachte immer wieder nichts Neues. Präzisieren Sie die Anfrage (ein genauer Name, ein bestimmter Aspekt) und senden Sie sie erneut.",
        "es": "No he podido terminar esta respuesta: la misma búsqueda volvía sin nada nuevo. Precise la petición (un nombre exacto, un aspecto concreto) y envíela de nuevo.",
        "it": "Non sono riuscito a completare questa risposta: la stessa ricerca tornava senza nulla di nuovo. Precisa la richiesta (un nome esatto, un aspetto preciso) e inviala di nuovo.",
    },
    "steps": {
        "fr": "Je n'ai pas pu terminer cette réponse avec le nombre d'étapes de recherche prévu pour une réponse. Posez une question plus ciblée, ou demandez la suite dans un nouveau message.",
        "en": "I could not finish this answer within the research steps one answer takes. Ask a more focused question, or ask for the rest in a new message.",
        "de": "Ich konnte diese Antwort nicht innerhalb der Rechercheschritte abschließen, die eine Antwort umfasst. Stellen Sie eine gezieltere Frage oder fragen Sie in einer neuen Nachricht nach dem Rest.",
        "es": "No he podido terminar esta respuesta con los pasos de búsqueda que admite una respuesta. Haga una pregunta más concreta o pida el resto en un nuevo mensaje.",
        "it": "Non sono riuscito a completare questa risposta con i passaggi di ricerca previsti per una risposta. Fai una domanda più mirata o chiedi il resto in un nuovo messaggio.",
    },
    "answer": {
        "fr": "Je n'ai pas pu rédiger une réponse exploitable cette fois. Renvoyez votre message, éventuellement reformulé.",
        "en": "I could not write a usable answer this time. Send your message again, rephrased if you like.",
        "de": "Diesmal konnte ich keine brauchbare Antwort schreiben. Senden Sie Ihre Nachricht erneut, gern umformuliert.",
        "es": "Esta vez no he podido redactar una respuesta utilizable. Envíe de nuevo su mensaje, reformulado si lo desea.",
        "it": "Questa volta non sono riuscito a scrivere una risposta utilizzabile. Invia di nuovo il messaggio, magari riformulato.",
    },
}
# The stop reasons of the tool loop (services.orchestrator.loop) that end a chat
# turn with one of the sentences above. Budget and deadline stops keep their own
# wording (D5): the budget sentence of the turn and the "took too long" one.
STOP_CATEGORIES = {
    "loop_detected": "loop",
    "tool_calls": "steps",
    "search_limit": "steps",
    "fetch_limit": "steps",
    "answer_step_limit": "steps",
    "model_calls": "steps",
    "protocol_completion_limit": "answer",
}
# Deadline stops of the loop: the person reads the deadline it ran into.
DEADLINE_STOPS = frozenset({"wall_clock", "answer_time"})


@_in_register
def stop_answer(reason: str, language: str) -> str | None:
    """The sentence a chat turn stopped for ``reason`` ends with, else None."""
    if reason in DEADLINE_STOPS:
        return _TOO_LONG.get(language, _TOO_LONG["en"])
    category = STOP_CATEGORIES.get(reason)
    if category is None:
        return None
    labels = _STOPPED[category]
    return labels.get(language, labels["en"])


# Diagnostics written by code for logs, records and API error bodies: the stop
# summary of the tool loop and the unexpected-failure detail of the stream. They
# are never part of an answer; each runs to the end of its line.
_DIAGNOSTIC = re.compile(
    r"(?:Explicit stop: [a-z_]+\.|The request did not complete because of an "
    r"unexpected failure \(\w+\))[^\n]*"
)


def internal_diagnostic(text: str) -> bool:
    """Whether ``text`` carries a diagnostic meant for logs, not for the person."""
    return bool(_DIAGNOSTIC.search(text))


def without_diagnostics(text: str) -> str:
    """``text`` without its diagnostic lines (see internal_diagnostic)."""
    if not internal_diagnostic(text):
        return text
    kept = _DIAGNOSTIC.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", kept).strip()


# API error bodies, in every format (Chat Completions, Responses, Messages; streamed
# or not; the assistant and the direct models). The code and the reason stay
# machine-readable fields; the human text is a sentence for people: never the
# loop's stop summary, a diagnostic for the logs or a bare code such as
# "provider_error" or "loop_detected" (staging -139, 2026-11-20). Budget refusals
# keep their own message with its measured values (D5).
NAMED_REFUSALS = frozenset({"cost", "cost_budget", "budget_limit", "quota_exceeded"})
_BARE_CODE = re.compile(r"[a-z][a-z0-9]*(?:[_.:-][a-z0-9]+)*")
# Text written for logs, not people: a traceback, a Python frame, an exception
# name with its message, a JSON body (audit 2026-11-21: they passed as the
# human text of a 5xx error).
_INTERNAL_TEXT = re.compile(
    r"Traceback \(most recent call last\)|File \"[^\"\n]+\.py\", line \d+"
    r"|\b[A-Z][A-Za-z]*(?:Error|Exception)\b\s*[:(]|^\s*[\[{]\s*\"",
    re.M,
)
PUBLIC_SENTENCES = frozenset(
    sentence
    for table in (_INTERRUPTED, _TOO_LONG, _UNEXPECTED, *_STOPPED.values())
    for sentence in table.values()
)


def failure_sentence(language: str, *codes: str | None) -> str:
    """The sentence of the first code that names a stop, a deadline or a provider
    failure, else the unexpected-failure sentence."""
    for code in codes:
        if code:
            sentence = stop_answer(code, language) or ui_failure(code, language)
            if sentence:
                return sentence
    return unexpected_failure(language)


def public_message(
    code: str, message: object, language: str = "en", reason: str | None = None
) -> str:
    """The human text of an API error with ``code``: ``message`` when it is written
    for people, else the sentence of ``reason`` or ``code`` (failure_sentence)."""
    text = message.strip() if isinstance(message, str) else ""
    if code in NAMED_REFUSALS:
        return text or code
    if (
        text
        and not internal_diagnostic(text)
        and not _BARE_CODE.fullmatch(text)
        and not _INTERNAL_TEXT.search(text)
    ):
        return text
    return failure_sentence(language, reason, code, text)


def generic_message(code: object, message: object) -> str:
    """The text of a failure a format keeps generic (no provider detail): a public
    sentence already written for this failure, else the sentence of its code."""
    if isinstance(message, str) and message.strip() in PUBLIC_SENTENCES:
        return message.strip()
    return failure_sentence("en", code if isinstance(code, str) else None)
