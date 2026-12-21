//! The application's own words, in the five languages of the interface.

pub fn lang() -> &'static str {
    let found = sys_locale::get_locale().unwrap_or_default().to_lowercase();
    ["fr", "de", "es", "it"].into_iter().find(|l| found.starts_with(l)).unwrap_or("en")
}

pub fn say(key: &str) -> &'static str {
    let fr = lang() == "fr";
    let (en, fr_, de, es, it): (&str, &str, &str, &str, &str) = match key {
        "computer" => ("This computer", "Cet ordinateur", "Dieser Computer", "Este ordenador", "Questo computer"),
        "link" => ("Connect this computer…", "Relier cet ordinateur…", "Diesen Computer verbinden…", "Conectar este ordenador…", "Collega questo computer…"),
        "cut" => ("Disconnect", "Couper la liaison", "Verbindung trennen", "Desconectar", "Scollega"),
        "forget" => ("Forget this computer", "Oublier cet ordinateur", "Diesen Computer vergessen", "Olvidar este ordenador", "Dimentica questo computer"),
        "server" => ("Change server…", "Changer de serveur…", "Server wechseln…", "Cambiar de servidor…", "Cambia server…"),
        "reload" => ("Reload", "Recharger", "Neu laden", "Recargar", "Ricarica"),
        "off" => ("Not connected", "Non relié", "Nicht verbunden", "No conectado", "Non collegato"),
        "working" => ("Connecting…", "Liaison en cours…", "Verbindung wird hergestellt…", "Conectando…", "Collegamento in corso…"),
        "connected" => ("Connected to Atlas", "Relié à Atlas", "Mit Atlas verbunden", "Conectado a Atlas", "Collegato ad Atlas"),
        "failed" => ("Could not connect", "Liaison impossible", "Verbindung nicht möglich", "No se pudo conectar", "Collegamento non riuscito"),
        "consent_title" => ("Connect this computer to Atlas?", "Relier cet ordinateur à Atlas ?", "Diesen Computer mit Atlas verbinden?", "¿Conectar este ordenador a Atlas?", "Collegare questo computer ad Atlas?"),
        "consent" => (
            "When you ask it in a conversation, Atlas will be able to read and change your files, run commands on this computer, and connect over SSH to the machines you already use.\n\nIt asks you before it deletes, publishes or acts on another machine. Your keychain, your SSH keys and the internal data of your other applications are closed to it; a password written in one of your documents is not. What it reads is sent to your Atlas server.\n\nYou can disconnect at any time; the connection ends when you quit Atlas.",
            "Quand tu le lui demandes dans une conversation, Atlas pourra lire et modifier tes fichiers, lancer des commandes sur cet ordinateur, et se connecter en SSH aux machines que tu utilises déjà.\n\nIl te demande ton accord avant de supprimer, de publier ou d'agir sur une autre machine. Ton trousseau, tes clés SSH et les données internes de tes autres applications lui sont fermés ; un mot de passe écrit dans un de tes documents, non. Ce qu'il lit est envoyé à ton serveur Atlas.\n\nTu peux couper la liaison à tout moment ; elle s'arrête quand tu quittes Atlas.",
            "Wenn du es in einem Gespräch verlangst, kann Atlas deine Dateien lesen und ändern, Befehle auf diesem Computer ausführen und sich per SSH mit den Maschinen verbinden, die du bereits nutzt.\n\nBevor es löscht, veröffentlicht oder auf einer anderen Maschine handelt, fragt es dich. Dein Schlüsselbund, deine SSH-Schlüssel und die internen Daten deiner anderen Programme bleiben ihm verschlossen; ein Passwort in einem deiner Dokumente nicht. Was es liest, geht an deinen Atlas-Server.\n\nDu kannst die Verbindung jederzeit trennen; sie endet, wenn du Atlas beendest.",
            "Cuando se lo pidas en una conversación, Atlas podrá leer y modificar tus archivos, ejecutar órdenes en este ordenador y conectarse por SSH a las máquinas que ya usas.\n\nTe pide permiso antes de borrar, publicar o actuar en otra máquina. Tu llavero, tus claves SSH y los datos internos de tus otras aplicaciones le están cerrados; una contraseña escrita en uno de tus documentos, no. Lo que lee se envía a tu servidor Atlas.\n\nPuedes desconectar en cualquier momento; la conexión termina al salir de Atlas.",
            "Quando glielo chiedi in una conversazione, Atlas potrà leggere e modificare i tuoi file, eseguire comandi su questo computer e collegarsi via SSH alle macchine che già usi.\n\nTi chiede il permesso prima di cancellare, pubblicare o agire su un'altra macchina. Il portachiavi, le chiavi SSH e i dati interni delle altre applicazioni gli restano chiusi; una password scritta in un tuo documento no. Ciò che legge viene inviato al tuo server Atlas.\n\nPuoi scollegare in qualsiasi momento; il collegamento termina quando esci da Atlas.",
        ),
        "yes" => ("Connect", "Relier", "Verbinden", "Conectar", "Collega"),
        "no" => ("Not now", "Pas maintenant", "Nicht jetzt", "Ahora no", "Non ora"),
        "sign_in_first" => ("Sign in to Atlas first, then connect this computer.", "Connecte-toi d'abord à Atlas, puis relie cet ordinateur.", "Melde dich zuerst bei Atlas an und verbinde dann diesen Computer.", "Inicia sesión en Atlas primero y luego conecta este ordenador.", "Accedi prima ad Atlas, poi collega questo computer."),
        _ => ("", "", "", "", ""),
    };
    let _ = fr;
    match lang() {
        "fr" => fr_,
        "de" => de,
        "es" => es,
        "it" => it,
        _ => en,
    }
}
