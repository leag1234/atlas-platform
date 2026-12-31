"""Commands written as `/name` at the start of a message.

A command is one exact word: the first of the message, slash included. Nothing
is read from the rest of the sentence, and a word this module does not know is
ordinary text. The names are the same in every language; what Atlas answers and
what the list says (chat-ui.js) are in the reader's.

`/status`, `/connections` and `/schedule` alone are answered from the stored
state, without a model. `/plan`, `/verify` and `/schedule <request>` are short
ways to write a request: the turn runs on the sentence they stand for, through
the paths any message takes.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import aiohttp

from packages.images import TextPart, VisionMessage
from services.retrieval.project_identity import ProjectError

if TYPE_CHECKING:
    from fastapi import Request

    from services.orchestrator.chat_schema import ChatRequest
    from services.orchestrator.interactions import Interaction

NAMES = ("status", "connections", "schedule", "plan", "verify")
# Shown per heading; the project pages hold the rest.
SHOWN = 8


@dataclass(frozen=True)
class Command:
    name: str
    rest: str

    @property
    def stored(self) -> bool:
        """Whether the answer is in the stored state alone."""
        return self.name in {"status", "connections"} or (
            self.name == "schedule" and not self.rest
        )


def parse(text: str) -> Command | None:
    words = text.strip().split(maxsplit=1)
    if not words or words[0] not in {"/" + name for name in NAMES}:
        return None
    return Command(words[0][1:], words[1].strip() if len(words) > 1 else "")


# The words of the answers and, under "ask_", what the person would have written
# instead of the command.
WORDS: dict[str, dict[str, str]] = {
    "en": {
        "ask_plan": "Propose a plan first: the steps, what each one produces and what you need from me. Do not start the work and do not change any file before I agree.",
        "ask_verify": "Check your last result against what I asked: open the files again, recompute the figures and look at the sources again. Say what holds, what is wrong and what could not be checked. Do not correct anything without telling me.",
        "ask_schedule": "Prepare this as a scheduled task that I will confirm:",
        "ago_now": "just now",
        "ago_minutes": "{n} min ago",
        "ago_hours": "{n} h ago",
        "supervisor": "Supervisor",
        "supervisor_on": "on",
        "supervisor_off": "off",
        "supervisor_unread": "{count} to read",
        "status": "Status",
        "moving": "In progress",
        "waiting": "Waiting for you",
        "stalled": "No progress",
        "failed": "Stopped by a failure",
        "over_budget": "Stopped by a spending limit",
        "finished": "Finished in the last 24 hours",
        "quiet": "Nothing is running and nothing is waiting for you.",
        "project": "project",
        "steps": "steps {done} of {total}",
        "seen": "last step {ago}",
        "more": "and {count} more",
        "tasks": "Scheduled tasks",
        "tasks_none": "No scheduled task.",
        "tasks_how": "To create one, write `/schedule` followed by what you want, in a project conversation.",
        "tasks_project": "A scheduled task belongs to a project: open a project conversation and write it there again.",
        "active": "on",
        "paused": "paused",
        "proposed": "waiting for your confirmation",
        "next": "next run {when} UTC",
        "spent": "Spent today",
        "limit": "of {limit}",
        "connections": "Connections",
        "connectors": "Services",
        "machines": "Computers",
        "connections_none": "No service or computer is connected.",
        "rights_read": "reading only",
        "rights_some": "{count} tools allowed",
        "connected": "connected",
        "awaiting_computer": "waiting for the computer",
        "tools_changed": "its tools changed: to be accepted again",
        "computer_offline": "computer off or not reachable",
        "configured": "set up",
        "verified": "checked",
        "unavailable": "The state could not be read just now. Try again in a moment.",
    },
    "fr": {
        "ask_plan": "Propose d’abord un plan : les étapes, ce que chacune produit et ce dont tu as besoin de ma part. Ne commence pas le travail et ne modifie aucun fichier avant mon accord.",
        "ask_verify": "Vérifie ton dernier résultat par rapport à ma demande : rouvre les fichiers, recalcule les chiffres et relis les sources. Dis ce qui est juste, ce qui est faux et ce qui n’a pas pu être vérifié. Ne corrige rien sans me le dire.",
        "ask_schedule": "Prépare ceci comme une tâche planifiée que je confirmerai :",
        "ago_now": "à l’instant",
        "ago_minutes": "il y a {n} min",
        "ago_hours": "il y a {n} h",
        "supervisor": "Superviseur",
        "supervisor_on": "activé",
        "supervisor_off": "désactivé",
        "supervisor_unread": "{count} à lire",
        "status": "État",
        "moving": "En cours",
        "waiting": "Attend votre réponse",
        "stalled": "Sans progrès",
        "failed": "Arrêté par un échec",
        "over_budget": "Arrêté par un plafond de dépense",
        "finished": "Terminé ces dernières 24 heures",
        "quiet": "Rien n’est en cours et rien n’attend votre réponse.",
        "project": "projet",
        "steps": "étapes : {done} sur {total}",
        "seen": "dernière étape {ago}",
        "more": "et {count} de plus",
        "tasks": "Tâches planifiées",
        "tasks_none": "Aucune tâche planifiée.",
        "tasks_how": "Pour en créer une, écrivez `/schedule` suivi de votre demande, dans une conversation de projet.",
        "tasks_project": "Une tâche planifiée appartient à un projet : ouvrez une conversation de projet et écrivez-la de nouveau là-bas.",
        "active": "active",
        "paused": "en pause",
        "proposed": "attend votre confirmation",
        "next": "prochaine exécution {when} UTC",
        "spent": "Dépensé aujourd’hui",
        "limit": "sur {limit}",
        "connections": "Connexions",
        "connectors": "Services",
        "machines": "Ordinateurs",
        "connections_none": "Aucun service ni ordinateur n’est relié.",
        "rights_read": "lecture seule",
        "rights_some": "{count} outils autorisés",
        "connected": "relié",
        "awaiting_computer": "attend l’ordinateur",
        "tools_changed": "ses outils ont changé : à accepter de nouveau",
        "computer_offline": "ordinateur éteint ou injoignable",
        "configured": "configuré",
        "verified": "vérifié",
        "unavailable": "L’état n’a pas pu être lu à l’instant. Réessayez dans un moment.",
    },
    "de": {
        "ask_plan": "Schlage zuerst einen Plan vor: die Schritte, was jeder ergibt und was du von mir brauchst. Beginne nicht mit der Arbeit und ändere keine Datei, bevor ich zustimme.",
        "ask_verify": "Prüfe dein letztes Ergebnis anhand meiner Anfrage: Öffne die Dateien erneut, rechne die Zahlen nach und lies die Quellen noch einmal. Sage, was stimmt, was falsch ist und was nicht geprüft werden konnte. Korrigiere nichts, ohne es mir zu sagen.",
        "ask_schedule": "Bereite dies als geplante Aufgabe vor, die ich bestätige:",
        "ago_now": "gerade eben",
        "ago_minutes": "vor {n} Min.",
        "ago_hours": "vor {n} Std.",
        "supervisor": "Supervisor",
        "supervisor_on": "ein",
        "supervisor_off": "aus",
        "supervisor_unread": "{count} zu lesen",
        "status": "Status",
        "moving": "In Arbeit",
        "waiting": "Wartet auf Sie",
        "stalled": "Kein Fortschritt",
        "failed": "Durch einen Fehler gestoppt",
        "over_budget": "Durch eine Ausgabengrenze gestoppt",
        "finished": "In den letzten 24 Stunden abgeschlossen",
        "quiet": "Nichts läuft und nichts wartet auf Sie.",
        "project": "Projekt",
        "steps": "Schritte: {done} von {total}",
        "seen": "letzter Schritt {ago}",
        "more": "und {count} weitere",
        "tasks": "Geplante Aufgaben",
        "tasks_none": "Keine geplante Aufgabe.",
        "tasks_how": "Um eine zu erstellen, schreiben Sie `/schedule` und danach Ihren Wunsch, in einer Projektunterhaltung.",
        "tasks_project": "Eine geplante Aufgabe gehört zu einem Projekt: Öffnen Sie eine Projektunterhaltung und schreiben Sie sie dort erneut.",
        "active": "aktiv",
        "paused": "pausiert",
        "proposed": "wartet auf Ihre Bestätigung",
        "next": "nächster Lauf {when} UTC",
        "spent": "Heute ausgegeben",
        "limit": "von {limit}",
        "connections": "Verbindungen",
        "connectors": "Dienste",
        "machines": "Computer",
        "connections_none": "Kein Dienst und kein Computer ist verbunden.",
        "rights_read": "nur Lesen",
        "rights_some": "{count} Werkzeuge erlaubt",
        "connected": "verbunden",
        "awaiting_computer": "wartet auf den Computer",
        "tools_changed": "seine Werkzeuge haben sich geändert: erneut zu akzeptieren",
        "computer_offline": "Computer aus oder nicht erreichbar",
        "configured": "eingerichtet",
        "verified": "geprüft",
        "unavailable": "Der Status konnte gerade nicht gelesen werden. Versuchen Sie es gleich noch einmal.",
    },
    "es": {
        "ask_plan": "Propón primero un plan: los pasos, lo que produce cada uno y lo que necesitas de mí. No empieces el trabajo ni cambies ningún archivo antes de que yo esté de acuerdo.",
        "ask_verify": "Comprueba tu último resultado con lo que pedí: vuelve a abrir los archivos, recalcula las cifras y relee las fuentes. Di qué es correcto, qué es incorrecto y qué no se pudo comprobar. No corrijas nada sin decírmelo.",
        "ask_schedule": "Prepara esto como una tarea programada que confirmaré:",
        "ago_now": "ahora mismo",
        "ago_minutes": "hace {n} min",
        "ago_hours": "hace {n} h",
        "supervisor": "Supervisor",
        "supervisor_on": "activado",
        "supervisor_off": "desactivado",
        "supervisor_unread": "{count} por leer",
        "status": "Estado",
        "moving": "En curso",
        "waiting": "Espera su respuesta",
        "stalled": "Sin avance",
        "failed": "Detenido por un fallo",
        "over_budget": "Detenido por un límite de gasto",
        "finished": "Terminado en las últimas 24 horas",
        "quiet": "Nada está en curso y nada espera su respuesta.",
        "project": "proyecto",
        "steps": "pasos: {done} de {total}",
        "seen": "último paso {ago}",
        "more": "y {count} más",
        "tasks": "Tareas programadas",
        "tasks_none": "Ninguna tarea programada.",
        "tasks_how": "Para crear una, escriba `/schedule` seguido de lo que desea, en una conversación de proyecto.",
        "tasks_project": "Una tarea programada pertenece a un proyecto: abra una conversación de proyecto y escríbala allí de nuevo.",
        "active": "activa",
        "paused": "en pausa",
        "proposed": "espera su confirmación",
        "next": "próxima ejecución {when} UTC",
        "spent": "Gastado hoy",
        "limit": "de {limit}",
        "connections": "Conexiones",
        "connectors": "Servicios",
        "machines": "Ordenadores",
        "connections_none": "No hay ningún servicio ni ordenador conectado.",
        "rights_read": "solo lectura",
        "rights_some": "{count} herramientas permitidas",
        "connected": "conectado",
        "awaiting_computer": "espera al ordenador",
        "tools_changed": "sus herramientas han cambiado: hay que aceptarlas de nuevo",
        "computer_offline": "ordenador apagado o inaccesible",
        "configured": "configurado",
        "verified": "comprobado",
        "unavailable": "No se pudo leer el estado en este momento. Inténtelo de nuevo en un instante.",
    },
    "it": {
        "ask_plan": "Proponi prima un piano: i passaggi, che cosa produce ciascuno e che cosa ti serve da me. Non iniziare il lavoro e non modificare alcun file prima del mio accordo.",
        "ask_verify": "Verifica il tuo ultimo risultato rispetto alla mia richiesta: riapri i file, ricalcola le cifre e rileggi le fonti. Di’ che cosa è giusto, che cosa è sbagliato e che cosa non è stato possibile verificare. Non correggere nulla senza dirmelo.",
        "ask_schedule": "Prepara questo come attività pianificata che confermerò:",
        "ago_now": "adesso",
        "ago_minutes": "{n} min fa",
        "ago_hours": "{n} h fa",
        "supervisor": "Supervisore",
        "supervisor_on": "attivo",
        "supervisor_off": "disattivato",
        "supervisor_unread": "{count} da leggere",
        "status": "Stato",
        "moving": "In corso",
        "waiting": "Attende la tua risposta",
        "stalled": "Nessun progresso",
        "failed": "Fermato da un errore",
        "over_budget": "Fermato da un limite di spesa",
        "finished": "Terminato nelle ultime 24 ore",
        "quiet": "Niente è in corso e niente attende la tua risposta.",
        "project": "progetto",
        "steps": "passaggi: {done} di {total}",
        "seen": "ultimo passaggio {ago}",
        "more": "e altri {count}",
        "tasks": "Attività pianificate",
        "tasks_none": "Nessuna attività pianificata.",
        "tasks_how": "Per crearne una, scrivi `/schedule` seguito da ciò che desideri, in una conversazione di progetto.",
        "tasks_project": "Un’attività pianificata appartiene a un progetto: apri una conversazione di progetto e scrivila di nuovo lì.",
        "active": "attiva",
        "paused": "in pausa",
        "proposed": "attende la tua conferma",
        "next": "prossima esecuzione {when} UTC",
        "spent": "Speso oggi",
        "limit": "su {limit}",
        "connections": "Connessioni",
        "connectors": "Servizi",
        "machines": "Computer",
        "connections_none": "Nessun servizio o computer è collegato.",
        "rights_read": "sola lettura",
        "rights_some": "{count} strumenti consentiti",
        "connected": "collegato",
        "awaiting_computer": "attende il computer",
        "tools_changed": "i suoi strumenti sono cambiati: da accettare di nuovo",
        "computer_offline": "computer spento o non raggiungibile",
        "configured": "configurato",
        "verified": "verificato",
        "unavailable": "Lo stato non può essere letto in questo momento. Riprova tra poco.",
    },
}
LANGUAGES = tuple(WORDS)


def spoken(request: ChatRequest, last: str = "") -> str:
    """The conversation's language, the command itself left out of it."""
    from packages.language import conversation_language

    locale = request.ui_locale if "ui_locale" in request.model_fields_set else "en"
    messages = list(request.messages[:-1])
    if last:
        messages.append(request.messages[-1].model_copy(update=dict(content=last)))
    found = (
        conversation_language(messages, locale)
        if any(message.role == "user" for message in messages)
        else locale
    )
    return found if found in LANGUAGES else "en"


def language(request: ChatRequest) -> str:
    """For an answer Atlas writes itself: the interface's language when it said
    one, else the conversation's."""
    if "ui_locale" in request.model_fields_set and request.ui_locale in LANGUAGES:
        return request.ui_locale
    return spoken(request)


def sentence(command: Command, lang: str) -> str:
    """The request a model command stands for, in the person's own voice."""
    asked = WORDS[lang]["ask_" + command.name]
    if not command.rest:
        return asked
    first, last = (
        (asked, command.rest) if command.name == "schedule" else (command.rest, asked)
    )
    return first + "\n\n" + last


def expanded(request: ChatRequest) -> list[VisionMessage]:
    """The messages, a model command replaced by the sentence it stands for."""
    command = parse(request.messages[-1].text)
    if command is None or command.stored:
        return request.messages
    last = request.messages[-1]
    words = sentence(command, spoken(request, command.rest))
    content: str | list[Any] = words
    if isinstance(last.content, list):
        # Attachments stay with the message.
        content = [
            TextPart(type="text", text=words),
            *(part for part in last.content if not isinstance(part, TextPart)),
        ]
    return [
        *request.messages[:-1],
        last.model_copy(update=dict(content=content)),
    ]


def ago(value: str, lang: str, now: datetime | None = None) -> str:
    try:
        seconds = (
            (now or datetime.now(timezone.utc)) - datetime.fromisoformat(value)
        ).total_seconds()
    except (ValueError, TypeError):
        seconds = 0
    if seconds < 60:
        return WORDS[lang]["ago_now"]
    if seconds < 3600:
        return WORDS[lang]["ago_minutes"].format(n=int(seconds // 60))
    return WORDS[lang]["ago_hours"].format(n=int(seconds // 3600))


def euros(value: Any, lang: str) -> str:
    amount = f"{float(value):.2f}"
    return "€" + amount if lang == "en" else amount.replace(".", ",") + " €"


def plain(value: Any) -> str:
    """A stored name as text: nothing in it is Markdown or a link."""
    text = " ".join(str(value or "").split())[:80]
    return "".join("\\" + c if c in "\\`*_[]<>|#" else c for c in text)


def link(org: str, row: dict[str, Any]) -> str:
    query = urlencode(
        dict(org=org, project=row["project_id"], conversation=row["conversation_id"])
    )
    return f"[{plain(row['title'])}](/?{query})"


def bullets(lines: list[str], words: dict[str, str]) -> list[str]:
    shown = ["- " + line for line in lines[:SHOWN]]
    if len(lines) > SHOWN:
        shown.append("- " + words["more"].format(count=len(lines) - SHOWN))
    return shown


def task_line(task: dict[str, Any], words: dict[str, str]) -> str:
    state = (
        words["proposed"]
        if task.get("proposal")
        else words["active"]
        if task.get("enabled")
        else words["paused"]
    )
    line = f"{plain(task['name'])} ({words['project']} {plain(task['project_name'])}) · {state}"
    if task.get("enabled") and task.get("next_run"):
        when = str(task["next_run"])[:16].replace("T", " ")
        line += " · " + words["next"].format(when=when)
    return line


def status_text(
    places: list[tuple[str, dict[str, Any]]],
    spent: tuple[Any, Any] | None,
    lang: str,
    now: datetime | None = None,
) -> str:
    """The state of everything the person has going on; places: (org, activity)."""
    words, parts = WORDS[lang], [f"**{WORDS[lang]['status']}**"]
    rows = [(org, row) for org, value in places for row in value["activity"]]
    quiet = True
    for kind in ("waiting", "moving", "stalled", "over_budget", "failed"):
        lines = []
        for org, row in rows:
            if said(row) != kind:
                continue
            line = f"{link(org, row)} ({words['project']} {plain(row['project_name'])})"
            if row["steps_total"]:
                line += " · " + words["steps"].format(
                    done=row["steps_done"], total=row["steps_total"]
                )
            line += " · " + words["seen"].format(ago=ago(row["progress_at"], lang, now))
            lines.append(line)
        if lines:
            quiet = False
            parts.append("\n".join([words[kind] + "\n", *bullets(lines, words)]))
    if quiet:
        parts.append(words["quiet"])
    done = sum(said(row) == "finished" for _, row in rows)
    facts = [f"{words['finished']}{colon(lang)} {done}"]
    tasks = [task for _, value in places for task in value["tasks"]]
    if tasks:
        active = sum(bool(task.get("enabled")) for task in tasks)
        facts.append(
            f"{words['tasks']}{colon(lang)} {active} {words['active']}, "
            f"{len(tasks) - active} {words['paused']}"
        )
    watching = [value["supervisor"] for _, value in places if "supervisor" in value]
    if watching:
        state = "on" if any(one["on"] for one in watching) else "off"
        line = f"{words['supervisor']}{colon(lang)} {words['supervisor_' + state]}"
        unread = sum(one["unread"] for one in watching)
        if unread:
            line += ", " + words["supervisor_unread"].format(count=unread)
        facts.append(line)
    if spent is not None:
        used, limit = spent
        line = f"{words['spent']}{colon(lang)} {euros(used, lang)}"
        if limit is not None:
            line += " " + words["limit"].format(limit=euros(limit, lang))
        facts.append(line)
    parts.append("\n".join("- " + fact for fact in facts))
    return "\n\n".join(parts)


def said(row: dict[str, Any]) -> str:
    """The situation as the person reads it: a turn that ended on a question to
    them waits for them."""
    return "waiting" if row.get("awaits_reply") else str(row["situation"])


def colon(lang: str) -> str:
    return " :" if lang == "fr" else ":"


def schedule_text(places: list[tuple[str, dict[str, Any]]], lang: str) -> str:
    words = WORDS[lang]
    tasks = [task for _, value in places for task in value["tasks"]]
    body = (
        "\n".join(bullets([task_line(task, words) for task in tasks], words))
        if tasks
        else words["tasks_none"]
    )
    return f"**{words['tasks']}**\n\n{body}\n\n{words['tasks_how']}"


def rights(connector: dict[str, Any], words: dict[str, str]) -> str:
    """What the member allowed this connector, from its stored policy."""
    allow = (connector.get("policy") or {}).get("allow")
    if "policy" not in connector:
        return ""
    return (
        words["rights_read"]
        if allow is None
        else words["rights_some"].format(count=len(allow))
    )


def connections_text(
    connectors: list[dict[str, Any]], machines: list[dict[str, Any]], lang: str
) -> str:
    words, parts = WORDS[lang], [f"**{WORDS[lang]['connections']}**"]
    services = []
    for value in connectors:
        said = [plain(value["name"]), words[state_of(value)], rights(value, words)]
        if value.get("computer"):
            said.append(plain(value["computer"]))
        services.append(" · ".join(part for part in said if part))
    if services:
        parts.append("\n".join([words["connectors"] + "\n", *bullets(services, words)]))
    computers = [
        " · ".join([plain(value["name"]), words[machine_state(value)]])
        for value in machines
    ]
    if computers:
        parts.append("\n".join([words["machines"] + "\n", *bullets(computers, words)]))
    if not services and not computers:
        parts.append(words["connections_none"])
    return "\n\n".join(parts)


def state_of(connector: dict[str, Any]) -> str:
    state = connector.get("state")
    return (
        str(state)
        if state
        in {"connected", "awaiting_computer", "tools_changed", "computer_offline"}
        else "configured"
    )


def machine_state(machine: dict[str, Any]) -> str:
    if machine.get("transport") == "relay":
        return "connected" if machine.get("connected") else "computer_offline"
    return "verified" if machine.get("status") == "verified" else "configured"


async def member_activity(subject: str) -> list[tuple[str, dict[str, Any]]]:
    """The member's activity in each of their organizations."""
    from services.orchestrator.code_api import ExecutionBroker

    async def one(org: str) -> tuple[str, dict[str, Any]]:
        broker = ExecutionBroker(subject, org, "")
        status, value = await broker.member("GET", "activity")
        if status != 200:
            raise ProjectError(503, "dependency_unavailable")
        return org, value

    return list(await asyncio.gather(*map(one, await organizations(subject))))


async def organizations(subject: str) -> list[str]:
    from services.orchestrator.project_ui import broker_identity

    async with aiohttp.ClientSession(
        trust_env=False, timeout=aiohttp.ClientTimeout(total=10)
    ) as client:
        found = await broker_identity(client, subject, None, None)
    return [str(item["org_id"]) for item in found["memberships"]]


async def connections(subject: str, lang: str) -> str:
    from services.orchestrator.code_api import ExecutionBroker
    from services.orchestrator.connectors import Client

    connectors: list[dict[str, Any]] = []
    machines: list[dict[str, Any]] = []
    for org in await organizations(subject):
        # "list" reads the stored connectors; it opens no connection to them.
        listed = await Client(subject, org).call("list", {})
        connectors += listed["connectors"]
        status, value = await ExecutionBroker(subject, org, "").member(
            "GET", "machines"
        )
        if status == 200:
            machines += value["items"]
    return connections_text(connectors, machines, lang)


async def spending(subject: str) -> tuple[Any, Any]:
    from services.orchestrator.budget_identity import person_bucket
    from services.orchestrator.daily_budget import DailyLedger

    ledger = DailyLedger()
    return ledger.spent_today(await person_bucket(subject, ledger))


async def stored_answer(command: Command, subject: str, lang: str) -> str:
    """The answer of a command that needs no model."""
    try:
        if command.name == "connections":
            return await connections(subject, lang)
        places = await member_activity(subject)
        if command.name == "schedule":
            return schedule_text(places, lang)
        return status_text(places, await spending(subject), lang)
    except (ProjectError, aiohttp.ClientError, TimeoutError, OSError) as exc:
        logging.getLogger(__name__).warning(
            "slash_command_unavailable name=%s kind=%s",
            command.name,
            type(exc).__name__,
        )
        return WORDS[lang]["unavailable"]


def command_of(request: ChatRequest) -> Command | None:
    """The command of this turn. An API client writes to the model: none there."""
    if request._api_key_request or request._scheduled_run:
        return None
    return parse(request.messages[-1].text)


async def identify(request: Request, payload: ChatRequest) -> None:
    """Who asks, for a stored answer in an ordinary conversation: the signed-in
    person of a browser call, else the account the interface asserts (the rule of
    connectors.authenticate)."""
    command = command_of(payload)
    if command is None or not command.stored or payload.org_id:
        return
    # No model reads this turn: no summary of the older messages either.
    payload.__dict__.pop("chat_state_dropped", None)
    from services.orchestrator.project_ui import browser_origin, verified_subject

    if (
        request.headers.get("origin") is not None
        or request.headers.get("sec-fetch-site") is not None
    ):
        try:
            browser_origin(request)
            async with aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=10)
            ) as client:
                subject = await verified_subject(request, client)
        except (ProjectError, aiohttp.ClientError, TimeoutError):
            subject = ""
    else:
        subject = request.headers.get("x-openwebui-user-email", "").strip()
    payload.__dict__["command_subject"] = subject


async def serve(payload: ChatRequest, item: Interaction) -> bool:
    """Whether an ordinary conversation's turn was answered here. A model
    command is put in words and left to run. Project turns are served by
    process_scoped_project."""
    command = None if payload.org_id else command_of(payload)
    if command is None:
        return False
    lang = language(payload)
    subject = str(payload.__dict__.get("command_subject") or "")
    if command.stored:
        item.reponse = (
            await stored_answer(command, subject, lang)
            if "@" in subject
            else WORDS[lang]["unavailable"]
        )
    elif command.name == "schedule":
        item.reponse = WORDS[lang]["tasks_project"]
    else:
        payload.messages = expanded(payload)
        return False
    item.state, item.cost_complete = "done", True
    return True
