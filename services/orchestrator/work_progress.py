"""Chat status of a turn that runs in Work behind the chat.

Work reports each step as a project event (a tool call that starts, ends or
fails) and announces each tool call when it starts (a "work_step" stream event,
never persisted). The chat interface renders only the status line of the
stream, so without this relay a document turn showed "Thinking…" for 70 to 200
seconds, then the answer (staging corpus 2026-11-12). Each event becomes a short
status in the conversation language, derived from the event kind and the tool
name only: never from arguments, outputs, paths, commands or user text.

Before the first step, the turn is being set up: scratch project, conversation
and session, workspace, and for code the engine container. That took 17 to 31
seconds of "Thinking…" (staging corpus 2026-11-12); the chat now says the
workspace is being prepared until Work reports its first step.
"""

from collections.abc import Callable, Mapping

# Service-owned UI labels, one table per supported conversation language.
LABELS: dict[str, dict[str, str]] = {
    "fr": {
        "preparing_workspace": "Préparation de l’espace de travail…",
        "waiting_for_approval": "En attente de votre approbation…",
        "planning": "Planification des étapes…",
        "reading_files": "Lecture des fichiers…",
        "writing_file": "Écriture du fichier…",
        "running_command": "Exécution d’une commande…",
        "publishing": "Publication du fichier…",
        "checking": "Vérification du résultat…",
        "preparing_document": "Préparation du document…",
        "machine": "Travail sur la machine…",
        "another_way": "Essai d’une autre façon…",
        "working": "Travail en cours…",
        "writing_document": "Rédaction du document… {sections} sections, {words} mots",
    },
    "en": {
        "preparing_workspace": "Preparing the workspace…",
        "waiting_for_approval": "Waiting for your approval…",
        "planning": "Planning the steps…",
        "reading_files": "Reading the files…",
        "writing_file": "Writing the file…",
        "running_command": "Running a command…",
        "publishing": "Publishing the file…",
        "checking": "Checking the result…",
        "preparing_document": "Preparing the document…",
        "machine": "Working on the machine…",
        "another_way": "Trying another way…",
        "working": "Working…",
        "writing_document": "Writing the document… {sections} sections, {words} words",
    },
    "de": {
        "preparing_workspace": "Arbeitsbereich vorbereiten…",
        "waiting_for_approval": "Warten auf Ihre Freigabe…",
        "planning": "Schritte planen…",
        "reading_files": "Dateien lesen…",
        "writing_file": "Datei schreiben…",
        "running_command": "Befehl ausführen…",
        "publishing": "Datei veröffentlichen…",
        "checking": "Ergebnis prüfen…",
        "preparing_document": "Dokument vorbereiten…",
        "machine": "Arbeit auf dem Rechner…",
        "another_way": "Ein anderer Weg wird versucht…",
        "working": "In Arbeit…",
        "writing_document": "Dokument wird geschrieben… {sections} Abschnitte, {words} Wörter",
    },
    "es": {
        "preparing_workspace": "Preparando el espacio de trabajo…",
        "waiting_for_approval": "Esperando su aprobación…",
        "planning": "Planificando los pasos…",
        "reading_files": "Leyendo los archivos…",
        "writing_file": "Escribiendo el archivo…",
        "running_command": "Ejecutando un comando…",
        "publishing": "Publicando el archivo…",
        "checking": "Comprobando el resultado…",
        "preparing_document": "Preparando el documento…",
        "machine": "Trabajando en la máquina…",
        "another_way": "Probando de otra manera…",
        "working": "Trabajando…",
        "writing_document": "Redactando el documento… {sections} secciones, {words} palabras",
    },
    "it": {
        "preparing_workspace": "Preparazione dell’area di lavoro…",
        "waiting_for_approval": "In attesa della tua approvazione…",
        "planning": "Pianificazione dei passaggi…",
        "reading_files": "Lettura dei file…",
        "writing_file": "Scrittura del file…",
        "running_command": "Esecuzione di un comando…",
        "publishing": "Pubblicazione del file…",
        "checking": "Verifica del risultato…",
        "preparing_document": "Preparazione del documento…",
        "machine": "Lavoro sulla macchina…",
        "another_way": "Tentativo in un altro modo…",
        "working": "Lavoro in corso…",
        "writing_document": "Stesura del documento… {sections} sezioni, {words} parole",
    },
}

# The plan of a turn (work_plan.py): its title with the estimate, the heading
# repeated in the final answer, and the steps of an app turn, which the code
# defines (one call writes the app, the code checks it and stores it). The
# "examined_" entries are the status block a governed Work turn adds to its
# reply (examiner_govern.py): counts of the exam's checks, then one line per
# check that failed or could not be verified, with the check's own statement.
# The three last ones are said when a turn delivered nothing new while an
# earlier examined result of the session exists (examiner_govern.Standing).
# The "stopped_" entries are the text of a turn a limit stopped that nobody
# could judge, and the "unsaved_" ones what became of a project file the turn
# changed and did not save, then what to ask (file_states.py).
PLAN_LABELS: dict[str, dict[str, str]] = {
    "fr": {
        "title": "Plan",
        "title_estimate": "Plan ({range})",
        "title_prudent": "Plan (quelques minutes)",
        "title_left": "Plan (encore {range})",
        "about": "environ {n} {unit}",
        "between": "{low} à {high} {unit}",
        "under": "moins de {n} {unit}",
        "done_in": "terminé en {duration}",
        "stopped_after": "arrêté après {duration}",
        "app_write": "Écrire l’application",
        "app_change": "Modifier l’application",
        "app_check": "Vérifier l’application",
        "app_deliver": "Vous livrer l’application",
        "pictures": "Dessiner les images",
        "run_write": "Écrire le programme",
        "run_run": "Le lancer et vérifier le résultat",
        "run_deliver": "Vous donner le résultat",
        "file_write": "Rédiger le contenu",
        "file_build": "Construire le fichier",
        "file_check": "Vérifier le fichier",
        "file_deliver": "Vous livrer le fichier",
        "state_completed": "fait",
        "state_in_progress": "en cours",
        "state_pending": "à faire",
        "state_failed": "échoué",
        "state_skipped": "non fait",
        "examined_counts": "**Vérifié par rapport à la demande** : {proven} sur {total} prouvés, {failed} en échec, {open} non vérifiés.",
        "craft_opens": "{files} : un fichier qui s’ouvre dans son propre format",
        "craft_pages": "{files} : pas de page presque vide quand le contenu tient sur moins de pages",
        "craft_cut_text": "{files} : tout le texte est visible, rien ne dépasse de la diapositive ou de la page",
        "craft_formulas": "{files} : aucune formule en erreur",
        "craft_empty_totals": "{files} : aucun total qui n’additionne que des cellules vides",
        "craft_picture": "{files} : une image lisible qui montre autre chose qu’une seule couleur",
        "craft_app_error": "{files} : une page qui s’ouvre sans erreur",
        "examined_failed_item": "En échec : {statement}",
        "examined_open_item": "Non vérifié : {statement}",
        "examined_not_verified": "**Ce résultat n’a pas été vérifié** : le contrôle indépendant n’a pas pu être exécuté.",
        "examined_restored": "La version précédente de {files} a été conservée : la suivante validait moins de points.",
        "examined_not_restored": "Une version précédente de {files} validait plus de points et n’a pas pu être rétablie.",
        "examined_restored_lost": "La version précédente de {files} a été conservée : la suivante ne respectait plus ce qui était déjà prouvé ({checks}).",
        "examined_not_restored_lost": "Une version précédente de {files} respectait encore ce qui était déjà prouvé ({checks}) et n’a pas pu être rétablie.",
        "examined_regressed": "Cette modification ne respecte plus ce qui était déjà vérifié : {checks}.",
        "examined_stopped": "Le travail s’est arrêté avant la fin : {reason}.",
        "examined_nothing_new": "**Cette demande n’a pas été réalisée** : aucun fichier n’a été modifié ni ajouté, et les fichiers du projet sont tels qu’ils étaient avant.",
        "examined_standing_counts": "État des fichiers existants, d’après leur dernier contrôle : {proven} sur {total} prouvés, {failed} en échec, {open} non vérifiés.",
        "examined_not_done_item": "Non fait : {statement}",
        "stopped_delivered": "Le travail s’est arrêté avant la fin : {reason}. Ce qui était fait est livré tel quel.",
        "stopped_tests_passed": "Le dernier lancement des tests a réussi.",
        "stopped_tests_failed": "Le dernier lancement des tests a échoué.",
        "stopped_tests_not_run": "Les tests n’ont pas été relancés sur l’état final.",
        "refused_title": "Non enregistré :",
        "refused_csv_inconsistent_columns": "ses lignes n’ont pas toutes le même nombre de colonnes ({rows})",
        "refused_row": "ligne {line} : {columns} au lieu de {expected}",
        "refused_more": "{more} de plus",
        "refused_csv_parse_error": "il est illisible en CSV à partir de la ligne {line}",
        "refused_text_not_utf8": "son texte n’est pas en UTF-8 (ligne {line})",
        "refused_text_empty": "il est vide",
        "refused_text_size_limit": "il est trop long : {measured} caractères, la limite est de {limit}",
        "refused_size_limit": "il est trop volumineux : {measured} octets, la limite est de {limit}",
        "refused_svg_not_well_formed": "son balisage est mal formé (ligne {line}, colonne {column})",
        "refused_svg_root_missing": "son élément racine n’est pas svg",
        "refused_svg_declaration_not_allowed": "il déclare un type de document ou des entités, ce qui n’est pas accepté",
        "refused_image_pixels_limit": "il a trop de pixels : la limite est de {limit}",
        "refused_invalid_image": "ce n’est pas une image qui peut être ouverte",
        "refused_format_mismatch": "son contenu n’est pas au format que son nom indique",
        "refused_artifact_unreadable": "il ne s’ouvre pas dans le format que son nom indique",
        "refused_unsupported_format": "les fichiers de ce type ne sont pas enregistrés",
        "refused_other": "il n’a pas pu être enregistré ({code})",
        "unsaved_waiting": "Proposé : {file}. La modification attend votre approbation sur sa carte, pendant 7 jours au plus ; le fichier du projet est inchangé d’ici là.",
        "unsaved_declined": "Non enregistré : {file}. Cette modification a été refusée ; le fichier du projet est inchangé.",
        "unsaved_expired": "Non enregistré : {file}. La proposition a expiré sans réponse ; le fichier du projet est inchangé.",
        "unsaved_unasked": "Non enregistré : {file}. Le travail s’est terminé avant que l’accord puisse être demandé ; le fichier du projet est inchangé.",
        "unsaved_unreadable": "Non proposé : {file}. Le travail s’est arrêté au milieu de la modification et le fichier ne s’ouvre pas en l’état ; le fichier du projet est inchangé.",
        "unsaved_changed": "Non enregistré : {file}. Le fichier du projet a changé depuis cette modification, et sa version actuelle est gardée.",
        "unsaved_broke": "Non appliqué : {file}. La nouvelle version ne respecte plus ce qui était déjà vérifié ; la version actuelle est gardée.",
        "unsaved_kept_broke": "La nouvelle version est conservée à part : il suffit de demander à Atlas de la corriger, ou de l’appliquer telle quelle.",
        "unsaved_failed": "Non enregistré : {file}. La modification n’a pas pu être écrite ; le fichier du projet est inchangé.",
        "unsaved_kept": "La modification est conservée : il suffit de demander à Atlas de la proposer à nouveau.",
        "unsaved_lost": "Il suffit de demander à Atlas de refaire la modification.",
        "unsaved_kept_unreadable": "La version inachevée est conservée : il suffit de demander à Atlas de la terminer.",
        "unsaved_kept_changed": "La modification est conservée à part : il suffit de demander à Atlas de la refaire sur la version actuelle.",
        "unsaved_lost_changed": "Il suffit de demander à Atlas de la refaire sur la version actuelle.",
    },
    "en": {
        "title": "Plan",
        "title_estimate": "Plan ({range})",
        "title_prudent": "Plan (a few minutes)",
        "title_left": "Plan ({range} left)",
        "about": "about {n} {unit}",
        "between": "{low} to {high} {unit}",
        "under": "under {n} {unit}",
        "done_in": "done in {duration}",
        "stopped_after": "stopped after {duration}",
        "app_write": "Write the app",
        "app_change": "Change the app",
        "app_check": "Check the app",
        "app_deliver": "Hand you the app",
        "pictures": "Draw the pictures",
        "run_write": "Write the program",
        "run_run": "Run it and check the result",
        "run_deliver": "Give you the result",
        "file_write": "Write the content",
        "file_build": "Build the file",
        "file_check": "Check the file",
        "file_deliver": "Hand you the file",
        "state_completed": "done",
        "state_in_progress": "in progress",
        "state_pending": "to do",
        "state_failed": "failed",
        "state_skipped": "not done",
        "examined_counts": "**Checked against the request**: {proven} of {total} proven, {failed} failed, {open} not verified.",
        "craft_opens": "{files}: a file that opens in its own format",
        "craft_pages": "{files}: no nearly empty page when the content fits on fewer pages",
        "craft_cut_text": "{files}: all the text is visible, nothing runs off a slide or a page",
        "craft_formulas": "{files}: no formula in error",
        "craft_empty_totals": "{files}: no total that adds up empty cells only",
        "craft_picture": "{files}: a readable picture that shows more than one single colour",
        "craft_app_error": "{files}: a page that opens without an error",
        "examined_failed_item": "Failed: {statement}",
        "examined_open_item": "Not verified: {statement}",
        "examined_not_verified": "**This result was not verified**: the independent check could not run.",
        "examined_restored": "The earlier version of {files} was kept: the later one passed fewer points.",
        "examined_not_restored": "An earlier version of {files} passed more points and could not be put back.",
        "examined_restored_lost": "The earlier version of {files} was kept: the later one no longer met what was already proven ({checks}).",
        "examined_not_restored_lost": "An earlier version of {files} still met what was already proven ({checks}) and could not be put back.",
        "examined_regressed": "This change no longer meets what was already verified: {checks}.",
        "examined_stopped": "The work stopped before its end: {reason}.",
        "examined_nothing_new": "**This request was not carried out**: no file was changed or added, and the project files are as they were before it.",
        "examined_standing_counts": "State of the existing files, as last checked: {proven} of {total} proven, {failed} failed, {open} not verified.",
        "examined_not_done_item": "Not done: {statement}",
        "stopped_delivered": "The work stopped before its end: {reason}. What was done is delivered as it stands.",
        "stopped_tests_passed": "The last test run passed.",
        "stopped_tests_failed": "The last test run failed.",
        "stopped_tests_not_run": "The tests were not run again on the final state.",
        "refused_title": "Not saved:",
        "refused_csv_inconsistent_columns": "its rows do not all have the same number of columns ({rows})",
        "refused_row": "line {line}: {columns} instead of {expected}",
        "refused_more": "{more} more",
        "refused_csv_parse_error": "it cannot be read as CSV from line {line}",
        "refused_text_not_utf8": "its text is not UTF-8 (line {line})",
        "refused_text_empty": "it is empty",
        "refused_text_size_limit": "it is too long: {measured} characters, the limit is {limit}",
        "refused_size_limit": "it is too large: {measured} bytes, the limit is {limit}",
        "refused_svg_not_well_formed": "its markup is not well formed (line {line}, column {column})",
        "refused_svg_root_missing": "its root element is not svg",
        "refused_svg_declaration_not_allowed": "it declares a document type or entities, which is not accepted",
        "refused_image_pixels_limit": "it has too many pixels: the limit is {limit}",
        "refused_invalid_image": "it is not an image that can be opened",
        "refused_format_mismatch": "its content is not in the format its name says",
        "refused_artifact_unreadable": "it cannot be opened in the format its name says",
        "refused_unsupported_format": "files of this type are not stored",
        "refused_other": "it could not be stored ({code})",
        "unsaved_waiting": "Proposed: {file}. The change waits for your approval on its card, for up to 7 days; the project file is unchanged until then.",
        "unsaved_declined": "Not saved: {file}. This change was declined; the project file is unchanged.",
        "unsaved_expired": "Not saved: {file}. The proposal expired without an answer; the project file is unchanged.",
        "unsaved_unasked": "Not saved: {file}. The turn ended before your approval could be asked; the project file is unchanged.",
        "unsaved_unreadable": "Not proposed: {file}. The work stopped in the middle of the change and the file does not open as it is; the project file is unchanged.",
        "unsaved_changed": "Not saved: {file}. The project file has changed since this change was made, and its current version stands.",
        "unsaved_broke": "Not applied: {file}. The new version no longer meets what was already verified; the current version stands.",
        "unsaved_kept_broke": "The new version is kept aside: ask Atlas to correct it, or to apply it as it is.",
        "unsaved_failed": "Not saved: {file}. The change could not be written; the project file is unchanged.",
        "unsaved_kept": "The change is kept: ask Atlas to propose it again.",
        "unsaved_lost": "Ask Atlas to make the change again.",
        "unsaved_kept_unreadable": "The unfinished version is kept: ask Atlas to finish it.",
        "unsaved_kept_changed": "The change is kept aside: ask Atlas to make it again on the current version.",
        "unsaved_lost_changed": "Ask Atlas to make the change again on the current version.",
    },
    "de": {
        "title": "Plan",
        "title_estimate": "Plan ({range})",
        "title_prudent": "Plan (einige Minuten)",
        "title_left": "Plan (noch {range})",
        "about": "etwa {n} {unit}",
        "between": "{low} bis {high} {unit}",
        "under": "unter {n} {unit}",
        "done_in": "erledigt in {duration}",
        "stopped_after": "angehalten nach {duration}",
        "app_write": "Die App schreiben",
        "app_change": "Die App ändern",
        "app_check": "Die App prüfen",
        "app_deliver": "Ihnen die App übergeben",
        "pictures": "Die Bilder zeichnen",
        "run_write": "Das Programm schreiben",
        "run_run": "Es ausführen und das Ergebnis prüfen",
        "run_deliver": "Ihnen das Ergebnis geben",
        "file_write": "Den Inhalt schreiben",
        "file_build": "Die Datei erstellen",
        "file_check": "Die Datei prüfen",
        "file_deliver": "Ihnen die Datei übergeben",
        "state_completed": "erledigt",
        "state_in_progress": "läuft",
        "state_pending": "offen",
        "state_failed": "fehlgeschlagen",
        "state_skipped": "nicht erledigt",
        "examined_counts": "**Gegen die Anfrage geprüft**: {proven} von {total} belegt, {failed} fehlgeschlagen, {open} nicht geprüft.",
        "craft_opens": "{files}: eine Datei, die sich in ihrem eigenen Format öffnet",
        "craft_pages": "{files}: keine fast leere Seite, wenn der Inhalt auf weniger Seiten passt",
        "craft_cut_text": "{files}: der ganze Text ist sichtbar, nichts ragt über die Folie oder Seite hinaus",
        "craft_formulas": "{files}: keine Formel mit Fehler",
        "craft_empty_totals": "{files}: keine Summe, die nur leere Zellen addiert",
        "craft_picture": "{files}: ein lesbares Bild, das mehr als eine einzige Farbe zeigt",
        "craft_app_error": "{files}: eine Seite, die sich ohne Fehler öffnet",
        "examined_failed_item": "Fehlgeschlagen: {statement}",
        "examined_open_item": "Nicht geprüft: {statement}",
        "examined_not_verified": "**Dieses Ergebnis wurde nicht geprüft**: Die unabhängige Prüfung konnte nicht ausgeführt werden.",
        "examined_restored": "Die frühere Version von {files} wurde beibehalten: Die spätere erfüllte weniger Punkte.",
        "examined_not_restored": "Eine frühere Version von {files} erfüllte mehr Punkte und konnte nicht wiederhergestellt werden.",
        "examined_restored_lost": "Die frühere Version von {files} wurde beibehalten: Die spätere erfüllte nicht mehr, was bereits belegt war ({checks}).",
        "examined_not_restored_lost": "Eine frühere Version von {files} erfüllte noch, was bereits belegt war ({checks}), und konnte nicht wiederhergestellt werden.",
        "examined_regressed": "Diese Änderung erfüllt nicht mehr, was bereits geprüft war: {checks}.",
        "examined_stopped": "Die Arbeit wurde vor dem Ende beendet: {reason}.",
        "examined_nothing_new": "**Diese Anfrage wurde nicht ausgeführt**: Keine Datei wurde geändert oder hinzugefügt, und die Projektdateien sind wie zuvor.",
        "examined_standing_counts": "Stand der vorhandenen Dateien laut ihrer letzten Prüfung: {proven} von {total} belegt, {failed} fehlgeschlagen, {open} nicht geprüft.",
        "examined_not_done_item": "Nicht erledigt: {statement}",
        "stopped_delivered": "Die Arbeit wurde vor dem Ende beendet: {reason}. Das bis dahin Erledigte wird so geliefert, wie es ist.",
        "stopped_tests_passed": "Der letzte Testlauf war erfolgreich.",
        "stopped_tests_failed": "Der letzte Testlauf ist fehlgeschlagen.",
        "stopped_tests_not_run": "Die Tests wurden am Endstand nicht erneut ausgeführt.",
        "refused_title": "Nicht gespeichert:",
        "refused_csv_inconsistent_columns": "ihre Zeilen haben nicht alle gleich viele Spalten ({rows})",
        "refused_row": "Zeile {line}: {columns} statt {expected}",
        "refused_more": "{more} weitere",
        "refused_csv_parse_error": "sie ist ab Zeile {line} nicht als CSV lesbar",
        "refused_text_not_utf8": "ihr Text ist nicht in UTF-8 (Zeile {line})",
        "refused_text_empty": "sie ist leer",
        "refused_text_size_limit": "sie ist zu lang: {measured} Zeichen, die Grenze liegt bei {limit}",
        "refused_size_limit": "sie ist zu groß: {measured} Bytes, die Grenze liegt bei {limit}",
        "refused_svg_not_well_formed": "ihr Markup ist nicht wohlgeformt (Zeile {line}, Spalte {column})",
        "refused_svg_root_missing": "ihr Wurzelelement ist nicht svg",
        "refused_svg_declaration_not_allowed": "sie deklariert einen Dokumenttyp oder Entitäten, was nicht zulässig ist",
        "refused_image_pixels_limit": "sie hat zu viele Pixel: die Grenze liegt bei {limit}",
        "refused_invalid_image": "sie ist kein Bild, das sich öffnen lässt",
        "refused_format_mismatch": "ihr Inhalt hat nicht das Format, das ihr Name angibt",
        "refused_artifact_unreadable": "sie lässt sich nicht in dem Format öffnen, das ihr Name angibt",
        "refused_unsupported_format": "Dateien dieses Typs werden nicht gespeichert",
        "refused_other": "sie konnte nicht gespeichert werden ({code})",
        "unsaved_waiting": "Vorgeschlagen: {file}. Die Änderung wartet auf ihrer Karte auf Ihre Freigabe, höchstens 7 Tage; bis dahin ist die Projektdatei unverändert.",
        "unsaved_declined": "Nicht gespeichert: {file}. Diese Änderung wurde abgelehnt; die Projektdatei ist unverändert.",
        "unsaved_expired": "Nicht gespeichert: {file}. Der Vorschlag ist ohne Antwort abgelaufen; die Projektdatei ist unverändert.",
        "unsaved_unasked": "Nicht gespeichert: {file}. Die Arbeit endete, bevor die Freigabe erfragt werden konnte; die Projektdatei ist unverändert.",
        "unsaved_unreadable": "Nicht vorgeschlagen: {file}. Die Arbeit endete mitten in der Änderung, und die Datei lässt sich so nicht öffnen; die Projektdatei ist unverändert.",
        "unsaved_changed": "Nicht gespeichert: {file}. Die Projektdatei hat sich seit dieser Änderung geändert, und ihre aktuelle Version bleibt bestehen.",
        "unsaved_broke": "Nicht übernommen: {file}. Die neue Version erfüllt nicht mehr, was bereits geprüft war; die aktuelle Version bleibt bestehen.",
        "unsaved_kept_broke": "Die neue Version ist gesondert aufbewahrt: Auf Nachfrage korrigiert Atlas sie oder übernimmt sie unverändert.",
        "unsaved_failed": "Nicht gespeichert: {file}. Die Änderung konnte nicht geschrieben werden; die Projektdatei ist unverändert.",
        "unsaved_kept": "Die Änderung ist aufbewahrt: Auf Nachfrage schlägt Atlas sie erneut vor.",
        "unsaved_lost": "Auf Nachfrage nimmt Atlas die Änderung erneut vor.",
        "unsaved_kept_unreadable": "Die unfertige Version ist aufbewahrt: Auf Nachfrage stellt Atlas sie fertig.",
        "unsaved_kept_changed": "Die Änderung ist gesondert aufbewahrt: Auf Nachfrage nimmt Atlas sie an der aktuellen Version erneut vor.",
        "unsaved_lost_changed": "Auf Nachfrage nimmt Atlas sie an der aktuellen Version erneut vor.",
    },
    "es": {
        "title": "Plan",
        "title_estimate": "Plan ({range})",
        "title_prudent": "Plan (unos minutos)",
        "title_left": "Plan (quedan {range})",
        "about": "unos {n} {unit}",
        "between": "de {low} a {high} {unit}",
        "under": "menos de {n} {unit}",
        "done_in": "hecho en {duration}",
        "stopped_after": "detenido tras {duration}",
        "app_write": "Escribir la aplicación",
        "app_change": "Modificar la aplicación",
        "app_check": "Comprobar la aplicación",
        "app_deliver": "Entregarle la aplicación",
        "pictures": "Dibujar las imágenes",
        "run_write": "Escribir el programa",
        "run_run": "Ejecutarlo y comprobar el resultado",
        "run_deliver": "Darle el resultado",
        "file_write": "Redactar el contenido",
        "file_build": "Crear el archivo",
        "file_check": "Comprobar el archivo",
        "file_deliver": "Entregarle el archivo",
        "state_completed": "hecho",
        "state_in_progress": "en curso",
        "state_pending": "pendiente",
        "state_failed": "fallido",
        "state_skipped": "no hecho",
        "examined_counts": "**Comprobado con la solicitud**: {proven} de {total} demostrados, {failed} fallidos, {open} sin verificar.",
        "craft_opens": "{files}: un archivo que se abre en su propio formato",
        "craft_pages": "{files}: ninguna página casi vacía cuando el contenido cabe en menos páginas",
        "craft_cut_text": "{files}: todo el texto es visible, nada se sale de la diapositiva o de la página",
        "craft_formulas": "{files}: ninguna fórmula con error",
        "craft_empty_totals": "{files}: ningún total que solo sume celdas vacías",
        "craft_picture": "{files}: una imagen legible que muestra algo más que un solo color",
        "craft_app_error": "{files}: una página que se abre sin errores",
        "examined_failed_item": "Fallido: {statement}",
        "examined_open_item": "Sin verificar: {statement}",
        "examined_not_verified": "**Este resultado no se ha verificado**: la comprobación independiente no pudo ejecutarse.",
        "examined_restored": "Se conservó la versión anterior de {files}: la posterior cumplía menos puntos.",
        "examined_not_restored": "Una versión anterior de {files} cumplía más puntos y no se pudo restablecer.",
        "examined_restored_lost": "Se conservó la versión anterior de {files}: la posterior ya no cumplía lo que estaba demostrado ({checks}).",
        "examined_not_restored_lost": "Una versión anterior de {files} aún cumplía lo que estaba demostrado ({checks}) y no se pudo restablecer.",
        "examined_regressed": "Este cambio ya no cumple lo que estaba comprobado: {checks}.",
        "examined_stopped": "El trabajo se detuvo antes del final: {reason}.",
        "examined_nothing_new": "**Esta solicitud no se ha realizado**: no se ha modificado ni añadido ningún archivo, y los archivos del proyecto están como estaban antes.",
        "examined_standing_counts": "Estado de los archivos existentes, según su última comprobación: {proven} de {total} demostrados, {failed} fallidos, {open} sin verificar.",
        "examined_not_done_item": "No realizado: {statement}",
        "stopped_delivered": "El trabajo se detuvo antes del final: {reason}. Lo que estaba hecho se entrega tal como está.",
        "stopped_tests_passed": "La última ejecución de las pruebas se superó.",
        "stopped_tests_failed": "La última ejecución de las pruebas falló.",
        "stopped_tests_not_run": "Las pruebas no se volvieron a ejecutar sobre el estado final.",
        "refused_title": "No guardado:",
        "refused_csv_inconsistent_columns": "sus filas no tienen todas el mismo número de columnas ({rows})",
        "refused_row": "línea {line}: {columns} en lugar de {expected}",
        "refused_more": "{more} más",
        "refused_csv_parse_error": "no se puede leer como CSV a partir de la línea {line}",
        "refused_text_not_utf8": "su texto no está en UTF-8 (línea {line})",
        "refused_text_empty": "está vacío",
        "refused_text_size_limit": "es demasiado largo: {measured} caracteres, el límite es {limit}",
        "refused_size_limit": "es demasiado grande: {measured} bytes, el límite es {limit}",
        "refused_svg_not_well_formed": "su marcado no está bien formado (línea {line}, columna {column})",
        "refused_svg_root_missing": "su elemento raíz no es svg",
        "refused_svg_declaration_not_allowed": "declara un tipo de documento o entidades, lo que no se acepta",
        "refused_image_pixels_limit": "tiene demasiados píxeles: el límite es {limit}",
        "refused_invalid_image": "no es una imagen que se pueda abrir",
        "refused_format_mismatch": "su contenido no tiene el formato que indica su nombre",
        "refused_artifact_unreadable": "no se puede abrir en el formato que indica su nombre",
        "refused_unsupported_format": "los archivos de este tipo no se guardan",
        "refused_other": "no se pudo guardar ({code})",
        "unsaved_waiting": "Propuesto: {file}. El cambio espera su aprobación en su tarjeta, durante 7 días como máximo; hasta entonces el archivo del proyecto no cambia.",
        "unsaved_declined": "No guardado: {file}. Este cambio fue rechazado; el archivo del proyecto no ha cambiado.",
        "unsaved_expired": "No guardado: {file}. La propuesta caducó sin respuesta; el archivo del proyecto no ha cambiado.",
        "unsaved_unasked": "No guardado: {file}. El trabajo terminó antes de poder pedir la aprobación; el archivo del proyecto no ha cambiado.",
        "unsaved_unreadable": "No propuesto: {file}. El trabajo se detuvo en mitad del cambio y el archivo no se abre tal como está; el archivo del proyecto no ha cambiado.",
        "unsaved_changed": "No guardado: {file}. El archivo del proyecto ha cambiado desde este cambio, y se mantiene su versión actual.",
        "unsaved_broke": "No aplicado: {file}. La nueva versión ya no cumple lo que estaba comprobado; se mantiene la versión actual.",
        "unsaved_kept_broke": "La nueva versión se conserva aparte: basta con pedir a Atlas que la corrija o que la aplique tal como está.",
        "unsaved_failed": "No guardado: {file}. No se pudo escribir el cambio; el archivo del proyecto no ha cambiado.",
        "unsaved_kept": "El cambio se conserva: basta con pedir a Atlas que lo proponga de nuevo.",
        "unsaved_lost": "Basta con pedir a Atlas que haga el cambio de nuevo.",
        "unsaved_kept_unreadable": "La versión inacabada se conserva: basta con pedir a Atlas que la termine.",
        "unsaved_kept_changed": "El cambio se conserva aparte: basta con pedir a Atlas que lo haga de nuevo sobre la versión actual.",
        "unsaved_lost_changed": "Basta con pedir a Atlas que lo haga de nuevo sobre la versión actual.",
    },
    "it": {
        "title": "Piano",
        "title_estimate": "Piano ({range})",
        "title_prudent": "Piano (qualche minuto)",
        "title_left": "Piano (ancora {range})",
        "about": "circa {n} {unit}",
        "between": "da {low} a {high} {unit}",
        "under": "meno di {n} {unit}",
        "done_in": "completato in {duration}",
        "stopped_after": "interrotto dopo {duration}",
        "app_write": "Scrivere l’app",
        "app_change": "Modificare l’app",
        "app_check": "Verificare l’app",
        "app_deliver": "Consegnarle l’app",
        "pictures": "Disegnare le immagini",
        "run_write": "Scrivere il programma",
        "run_run": "Eseguirlo e verificare il risultato",
        "run_deliver": "Darle il risultato",
        "file_write": "Scrivere il contenuto",
        "file_build": "Creare il file",
        "file_check": "Verificare il file",
        "file_deliver": "Consegnarle il file",
        "state_completed": "fatto",
        "state_in_progress": "in corso",
        "state_pending": "da fare",
        "state_failed": "non riuscito",
        "state_skipped": "non fatto",
        "examined_counts": "**Verificato rispetto alla richiesta**: {proven} su {total} dimostrati, {failed} non riusciti, {open} non verificati.",
        "craft_opens": "{files}: un file che si apre nel proprio formato",
        "craft_pages": "{files}: nessuna pagina quasi vuota quando il contenuto sta in meno pagine",
        "craft_cut_text": "{files}: tutto il testo è visibile, nulla esce dalla diapositiva o dalla pagina",
        "craft_formulas": "{files}: nessuna formula in errore",
        "craft_empty_totals": "{files}: nessun totale che somma solo celle vuote",
        "craft_picture": "{files}: un’immagine leggibile che mostra più di un solo colore",
        "craft_app_error": "{files}: una pagina che si apre senza errori",
        "examined_failed_item": "Non riuscito: {statement}",
        "examined_open_item": "Non verificato: {statement}",
        "examined_not_verified": "**Questo risultato non è stato verificato**: il controllo indipendente non ha potuto essere eseguito.",
        "examined_restored": "È stata mantenuta la versione precedente di {files}: quella successiva soddisfaceva meno punti.",
        "examined_not_restored": "Una versione precedente di {files} soddisfaceva più punti e non è stato possibile ripristinarla.",
        "examined_restored_lost": "È stata mantenuta la versione precedente di {files}: quella successiva non rispettava più ciò che era già dimostrato ({checks}).",
        "examined_not_restored_lost": "Una versione precedente di {files} rispettava ancora ciò che era già dimostrato ({checks}) e non è stato possibile ripristinarla.",
        "examined_regressed": "Questa modifica non rispetta più ciò che era già verificato: {checks}.",
        "examined_stopped": "Il lavoro si è interrotto prima della fine: {reason}.",
        "examined_nothing_new": "**Questa richiesta non è stata eseguita**: nessun file è stato modificato o aggiunto, e i file del progetto sono come erano prima.",
        "examined_standing_counts": "Stato dei file esistenti, secondo il loro ultimo controllo: {proven} su {total} dimostrati, {failed} non riusciti, {open} non verificati.",
        "examined_not_done_item": "Non eseguito: {statement}",
        "stopped_delivered": "Il lavoro si è interrotto prima della fine: {reason}. Quanto era fatto viene consegnato così com’è.",
        "stopped_tests_passed": "L’ultima esecuzione dei test è riuscita.",
        "stopped_tests_failed": "L’ultima esecuzione dei test è fallita.",
        "stopped_tests_not_run": "I test non sono stati eseguiti di nuovo sullo stato finale.",
        "refused_title": "Non salvato:",
        "refused_csv_inconsistent_columns": "le sue righe non hanno tutte lo stesso numero di colonne ({rows})",
        "refused_row": "riga {line}: {columns} invece di {expected}",
        "refused_more": "altre {more}",
        "refused_csv_parse_error": "non è leggibile come CSV a partire dalla riga {line}",
        "refused_text_not_utf8": "il suo testo non è in UTF-8 (riga {line})",
        "refused_text_empty": "è vuoto",
        "refused_text_size_limit": "è troppo lungo: {measured} caratteri, il limite è {limit}",
        "refused_size_limit": "è troppo grande: {measured} byte, il limite è {limit}",
        "refused_svg_not_well_formed": "il suo markup non è ben formato (riga {line}, colonna {column})",
        "refused_svg_root_missing": "il suo elemento radice non è svg",
        "refused_svg_declaration_not_allowed": "dichiara un tipo di documento o entità, il che non è accettato",
        "refused_image_pixels_limit": "ha troppi pixel: il limite è {limit}",
        "refused_invalid_image": "non è un'immagine che si possa aprire",
        "refused_format_mismatch": "il suo contenuto non è nel formato indicato dal nome",
        "refused_artifact_unreadable": "non si apre nel formato indicato dal nome",
        "refused_unsupported_format": "i file di questo tipo non vengono salvati",
        "refused_other": "non è stato possibile salvarlo ({code})",
        "unsaved_waiting": "Proposto: {file}. La modifica attende la sua approvazione sulla sua scheda, per 7 giorni al massimo; fino ad allora il file del progetto è invariato.",
        "unsaved_declined": "Non salvato: {file}. Questa modifica è stata rifiutata; il file del progetto è invariato.",
        "unsaved_expired": "Non salvato: {file}. La proposta è scaduta senza risposta; il file del progetto è invariato.",
        "unsaved_unasked": "Non salvato: {file}. Il lavoro è terminato prima di poter chiedere l’approvazione; il file del progetto è invariato.",
        "unsaved_unreadable": "Non proposto: {file}. Il lavoro si è interrotto a metà della modifica e il file non si apre così com’è; il file del progetto è invariato.",
        "unsaved_changed": "Non salvato: {file}. Il file del progetto è cambiato dopo questa modifica, e resta la sua versione attuale.",
        "unsaved_broke": "Non applicato: {file}. La nuova versione non rispetta più ciò che era già verificato; resta la versione attuale.",
        "unsaved_kept_broke": "La nuova versione è conservata a parte: basta chiedere ad Atlas di correggerla o di applicarla così com’è.",
        "unsaved_failed": "Non salvato: {file}. La modifica non ha potuto essere scritta; il file del progetto è invariato.",
        "unsaved_kept": "La modifica è conservata: basta chiedere ad Atlas di proporla di nuovo.",
        "unsaved_lost": "Basta chiedere ad Atlas di rifare la modifica.",
        "unsaved_kept_unreadable": "La versione incompiuta è conservata: basta chiedere ad Atlas di finirla.",
        "unsaved_kept_changed": "La modifica è conservata a parte: basta chiedere ad Atlas di rifarla sulla versione attuale.",
        "unsaved_lost_changed": "Basta chiedere ad Atlas di rifarla sulla versione attuale.",
    },
}
# Units are the same short forms in the five languages, except German minutes.
UNITS = {"minutes": {"de": "Min."}, "hours": {}}


def plan_label(language: str, key: str, **values: object) -> str:
    table = PLAN_LABELS.get(language, PLAN_LABELS["en"])
    return table[key].format(**values)


def unit(language: str, name: str) -> str:
    return UNITS[name].get(language, "min" if name == "minutes" else "h")


def duration_range(language: str, low_seconds: float, high_seconds: float) -> str:
    """'2 to 4 min', 'about 3 min', 'under 2 min', '1 to 2 h': whole units.

    The lower bound is rounded down and the upper bound up, so the shown range
    holds the computed one.
    """
    import math

    hours = high_seconds >= 90 * 60
    size = 3600.0 if hours else 60.0
    name = unit(language, "hours" if hours else "minutes")
    low = math.floor(low_seconds / size)
    high = max(1, math.ceil(high_seconds / size))
    if low < 1:
        return plan_label(language, "under", n=high, unit=name)
    if low >= high:
        return plan_label(language, "about", n=high, unit=name)
    return plan_label(language, "between", low=low, high=high, unit=name)


def elapsed(language: str, seconds: float) -> str:
    """'45 s', '2 min 10 s', '1 h 5 min'."""
    total = max(0, round(seconds))
    if total < 60:
        return f"{total} s"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} {unit(language, 'minutes')} {rest} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} {unit(language, 'minutes')}"


# Activities the chat stream already labels itself (activity-labels.json and the
# guest table): their own label is kept, so one step never has two wordings.
CHAT_ACTIVITIES = {
    "web_search": "web_search",
    "websearch": "web_search",
    "web_fetch": "web_fetch",
    "webfetch": "web_fetch",
    "read_document": "reading_document",
    "generate_image": "generate_image",
    "make_pictures": "generate_image",
}

# Tool names of the Work loop and of the code engine, by step kind.
STEPS = {
    "update_plan": "planning",
    "todowrite": "planning",
    "todoread": "planning",
    "read_file": "reading_files",
    "list_dir": "reading_files",
    "search": "reading_files",
    "read": "reading_files",
    "list": "reading_files",
    "glob": "reading_files",
    "grep": "reading_files",
    "compare_documents": "reading_files",
    "reopen_result": "reading_files",
    "write_file": "writing_file",
    "edit_file": "writing_file",
    "write": "writing_file",
    "edit": "writing_file",
    "multiedit": "writing_file",
    "patch": "writing_file",
    "apply_patch": "writing_file",
    "organize_files": "writing_file",
    "convert_document": "writing_file",
    "run_command": "running_command",
    "bash": "running_command",
    "publish_document": "publishing",
    "build_office_file": "publishing",
    "publish_scheduled_file": "publishing",
    # The examination of the delivered result (examiner_govern.STATUS_TOOL).
    "examine_result": "checking",
    # Another model takes the turn over (takeover.STATUS_TOOL).
    "try_another_way": "another_way",
    "list_targets": "machine",
    "remote_run": "machine",
    "remote_fetch": "machine",
    "remote_status": "machine",
}

# Internal bookkeeping steps: the status shown before them stays.
SILENT = frozenset(
    {
        "switch_tool_group",
        "find_connector_tools",
        "load_skill",
        "project_memory",
        "request_approval",
        "propose_scheduled_task",
        "wait_for_person",
    }
)

# The tools that hand a file to the person (work_tool_selection.DELIVERY and
# SCHEDULED_DELIVERY): once one succeeded the status is the final check, and
# the plan counts the file as made and published (work_plan.PUBLICATIONS).
PUBLISHING = frozenset(tool for tool, kind in STEPS.items() if kind == "publishing")

# The status changes at most this often; the stream heartbeat shows the latest one.
MINIMUM_INTERVAL_SECONDS = 1.0


def label(language: str, step: str) -> str:
    table = LABELS.get(language, LABELS["en"])
    return table.get(step, table["working"])


def step_kind(tool: str) -> str:
    if tool in STEPS:
        return STEPS[tool]
    if tool.startswith("machine_"):
        return "machine"
    return "working"


class WorkProgress:
    """Turns Work's project events into (activity, description) for the chat status.

    The activity is a key the chat stream already labels (web_search, thinking,
    ...) with an empty description, or "work_step" with a label of this module.
    """

    def __init__(self, language: str, file_turn: Callable[[], bool]) -> None:
        self.language = language if language in LABELS else "en"
        self.file_turn = file_turn
        self.published = False
        self.last_shown: float | None = None
        # Between the hand-over to Work and its first step.
        self.preparing = False

    def phase(self, name: str) -> tuple[str, str] | None:
        """The status for a hand-over phase announced by the chat (chat_work.py).

        "preparing": the turn goes to Work, which sets up its workspace.
        "declined": the chat answers this turn by itself after all.
        """
        if name == "preparing":
            self.preparing = True
            return "work_step", label(self.language, "preparing_workspace")
        if name == "declined":
            self.preparing = False
            return "thinking", ""
        if name == "waiting_for_approval":
            return "work_step", label(self.language, "waiting_for_approval")
        return None

    def _waiting(self) -> tuple[str, str]:
        # Between two steps the model works on the next one: in a file turn,
        # that is the document until it is published, then the final check.
        if self.published:
            return "work_step", label(self.language, "checking")
        if self.file_turn():
            return "work_step", label(self.language, "preparing_document")
        return "thinking", ""

    def _running(self, tool: str) -> tuple[str, str]:
        if tool in CHAT_ACTIVITIES:
            return CHAT_ACTIVITIES[tool], ""
        return "work_step", label(self.language, step_kind(tool))

    def step(self, event: Mapping[str, object]) -> tuple[str, str] | None:
        """The status for one project event, or None to keep the current one."""
        kind = str(event.get("type") or "")
        tool = str(event.get("tool") or "")
        status = str(event.get("status") or "")
        if kind == "workspace" and status == "running":
            # The turn holds its session and prepares its workspace: the
            # preparing status stays.
            return None
        if kind == "workspace":
            # The workspace is ready, but a code turn still starts its engine and
            # the model has not chosen a step yet: the preparing status stays,
            # unless the document is what is being prepared.
            if self.preparing and not self.file_turn():
                return None
            self.preparing = False
            return self._waiting()
        if kind == "plan":
            return None
        if kind != "tool" or not tool or tool in SILENT:
            return None
        self.preparing = False
        if status in {"pending", "running"}:
            return self._running(tool)
        if status == "completed" and tool in PUBLISHING:
            self.published = True
        if status not in {"completed", "failed"}:
            return None
        return self._waiting()

    def writing(self, sections: object, words: object) -> tuple[str, str] | None:
        """The status while Work writes a document as streamed text (document_stream.py).

        Sizes only, never the text: the counts of headings and words so far.
        """
        if type(sections) is not int or type(words) is not int:
            return None
        if sections < 0 or words < 0:
            return None
        self.preparing = False
        table = LABELS[self.language]
        return "work_step", table["writing_document"].format(
            sections=sections, words=words
        )

    def due(self, now: float) -> bool:
        """Whether a status may be sent now (throttled to one per interval)."""
        if (
            self.last_shown is not None
            and now - self.last_shown < MINIMUM_INTERVAL_SECONDS
        ):
            return False
        self.last_shown = now
        return True
