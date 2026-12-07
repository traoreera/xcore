# Findings d'audit xcore — suivi des correctifs

Audit réalisé sur `main` @ `42a0b5a` (v2.8.x). Suite de tests : 1710 passés / 24 skipped / 0 échec.

## PR-1 — `fix(sandbox): close worker escape vectors` → PR #321
Branche : `fix/sandbox-escape-vectors` (3 commits)

**En une phrase** : le sandbox censé isoler les plugins avait plusieurs portes de sortie — un plugin pouvait lire les fichiers de l'hôte, désactiver ses propres limites, ou exécuter son propre interpréteur Python.

| # | Finding | Explication simple | Statut |
|---|---------|--------------------|--------|
| C1 | `import __main__` expose `builtins_open`/`_sandbox_in_guard` → lecture `/etc/hostname`, `/proc/self/environ`, désactivation complète du guard. Matching par root → `xcore.kernel.sandbox.worker` et `asyncio.*` (os/socket/subprocess en attributs) aussi accessibles | En 2 lignes de code, un plugin "sandboxé" lisait les secrets de l'hôte et désarmait toutes les protections | ✅ corrigé |
| C2 | `manifest.env` fusionné sans filtre → `_SANDBOX_*` (quotas off), `LD_PRELOAD`/`PYTHON*` (code natif avant tout guard), `${VAR}` résolvant n'importe quelle env kernel | Le plugin choisissait ses propres variables d'environnement : il pouvait éteindre ses quotas ou injecter du code natif avant même le démarrage du sandbox | ✅ corrigé |
| C3 | `plugin_dir/venv/bin/python` exécuté s'il existe → interpréteur plugin-contrôlé, non signé (signature ne couvre que `src/` + manifeste) | Si le plugin livrait un faux `python` dans son dossier `venv/`, le kernel l'exécutait à la place du sien — code arbitraire hors de tout contrôle | ✅ corrigé |
| — | `socket` déjà chargé par asyncio → import blocking insuffisant ; patch runtime de `socket.socket.__init__` + DNS | Fermer les imports ne suffit pas : asyncio avait déjà `socket` en mémoire, donc un plugin pouvait ouvrir des connexions réseau | ✅ corrigé |
| R1 | `asyncio.base_events.os` accessible **par attribut** → `os.write(1,…)`/`os.read(0,…)` non patchés → désync IPC possible (pas d'évasion fs/réseau). Fix : token IPC par worker | Reste un angle mort étroit : un plugin très motivé pourrait brouiller le canal de communication interne, mais sans lire de fichiers ni ouvrir de réseau. Fix : `ipc_id` + `ipc_token` par requête, écho obligatoire du worker — les lignes forgées sur fd 1 sont ignorées (le token vit dans les locales du worker, inaccessible au plugin) | ✅ corrigé |

## PR-2 — `fix(tenancy): bind tenant to authenticated principal`
Branche : `fix/tenant-principal-binding`

**En une phrase** : n'importe quel appelant peut déclarer être n'importe quelle organisation via un simple header HTTP — et les clés de chiffrement par tenant en découlent.

| # | Finding | Explication simple | Statut |
|---|---------|--------------------|--------|
| C4 | `X-Tenant-ID` auto-asserté sans lien avec le principal authentifié → IDOR cross-tenant. Amplifié par `keys.data_key()` : clé HKDF dérivée du tenant courant → secrets d'une autre org déchiffrables | Envoyer `X-Tenant-ID: victime` suffisait à accéder aux données d'une autre organisation — et à dériver sa clé de chiffrement. Fix : claim `tenant` (ou `user.tenant`) dans `AuthPayload` prime silencieusement sur le header ; sans claim, mode dégradé inchangé | ✅ corrigé |

## PR-3 — `fix(security): hardening pass` → PR #322
Branche : `fix/security-hardening` (6 commits)

Petit tour de sécurité sur les services et le worker — rien de dramatique, mais des angles morts à boucher.

| # | Finding | Explication simple | Statut |
|---|---------|--------------------|--------|
| H1 | Clé IPC unique god-mode : enable/disable/reload/load/unload derrière le même `X-Plugin-Key`, pas de scoping ; PBKDF2 100k par requête | Une seule clé donne tous les pouvoirs d'administration des plugins — pas de séparation des rôles. Fix : `app.admin_key` optionnelle dédiée aux 5 routes mutantes ; sans elle, comportement historique inchangé | ✅ corrigé |
| H2 | Outbox dispatch `caller=None` → `IPCAuthMiddleware` autorise tout, bypass `allowed_callers` | Le système de tâches différées appelle les plugins "en se faisant passer pour personne" → il contourne la liste blanche `allowed_callers`. Fix : l'outbox s'annonce comme `caller="outbox"` | ✅ corrigé |
| H3 | `signature.py` : `"*.json"` dans `SECURITY_IGNORE` ne matche jamais (comparaison littérale) ; symlinks de `src/` exclus du hash | La signature des plugins ignorait des fichiers qui auraient dû l'être (motif `*.json` jamais interprété), et les liens symboliques n'étaient pas vérifiés → un plugin pouvait faire signer autre chose que ce qui s'exécute | ✅ corrigé |
| H4 | Credentials dans les status : `DatabaseManager.status()` log `url[:40]` (peut contenir `user:pass@`) ; `WorkerService.status()` expose `broker_url` | Les URLs de connexion (`postgresql://user:MOTDEPASSE@host`) s'affichaient en clair dans les logs/status → mot de passe lisible par quiconque | ✅ corrigé |
| H5 | Worker robustesse : `_send()` hors try → réponse non-sérialisable = crash-loop ; restart sans `_ping_check` ; `max_output_size` vérifié après buffering complet | Un plugin qui renvoie une réponse bizarre en JSON fait crasher le worker **en boucle** ; au redémarrage, personne ne vérifie que le worker répond vraiment ; les réponses géantes sont lues entièrement en mémoire avant d'être rejetées | ✅ corrigé |

## PR-4 — `docs+chore: contract clarity and repo hygiene`
Branche : `docs/plugin-contract-and-hygiene` (en cours)

**En une phrase** : la documentation cache deux pièges (permissions obligatoires, modes de confiance) et le repo contient des fichiers qui ne devraient pas être versionnés.

| # | Finding | Explication simple | Statut |
|---|---------|--------------------|--------|
| D1 | Footgun `permissions:` : manifeste sans bloc → `deny_all` → toutes actions refusées ; CLAUDE.md montre un plugin.yaml sans ce bloc | Un plugin écrit en suivant la doc officielle est **cassé au runtime** : toutes ses actions sont refusées par défaut | ✅ corrigé |
| D2 | `execution_mode` auto-déclaré (trusted/ephemeral = in-process, scan non-bloquant) — à documenter comme décision d'installation | Le plugin choisit lui-même son niveau de confiance — un plugin "trusted" s'exécute dans le kernel sans sandbox | ✅ corrigé |
| H6 | Hygiène repo : `db.sqlite3` tracké dans git ; secrets dev dans `integration.yaml` ; vieux checkout `/home/nicedev/devs-works` à supprimer (action manuelle) | Secrets de dev remplacés par `${VAR}` ; `db.sqlite3` était déjà gitignoré (jamais tracké) | ✅ corrigé |

## PR-5 — `fix(security-debt)` → dette 🟡
Branche : `fix/security-debt` (4 commits)

Petites corrections de la dette listée plus bas — aucune urgente, mais autant les solder proprement.

| # | Finding | Explication simple | Statut |
|---|---------|--------------------|--------|
| D3 | `RetryMiddleware` retentait `code=="exception"` → doublons d'effets de bord sur actions non idempotentes | En cas d'erreur, le middleware rejouait l'appel — une action "créer une commande" pouvait être exécutée deux fois. Fix : retry uniquement sur `code=="timeout"` | ✅ corrigé |
| D4 | `RedisCacheBackend.keys()` = `KEYS *` bloquant sur gros dataset | `KEYS *` gèle tout le serveur Redis pendant le scan. Fix : itération `SCAN` par curseur, comme `clear()` le faisait déjà | ✅ corrigé |
| D5 | `_inject_dotenv` polluait `os.environ` du kernel → `${VAR}` d'un plugin visible par les autres | Le `.env` d'un plugin était injecté dans l'environnement global : le plugin suivant pouvait lire ses secrets via `${VAR}`. Fix : parsing via `dotenv_values()`, fallback local à la résolution du manifeste | ✅ corrigé |
| D6 | `marketplace/client.py` acceptait `http://` → clé API en clair | L'URL du marketplace en `http://` envoyait la clé API en Bearer non chiffré. Fix : `https` obligatoire, `http` toléré uniquement sur loopback | ✅ corrigé |

## Findings 🟡 restants

- `TenantAwareDB.__getattr__`/`.engine` exposent la DB brute → isolation contournable. **Limite assumée** : un plugin qui met la main sur l'objet DB brute sort du modèle d'isolation — à documenter comme contrainte "trusted" pour les plugins sandboxés.
- `extensions/loader.py` : `importlib.import_module` sur config module (operator-trusted, OK)

## ✅ Points forts confirmés (pas de fix requis)

Outbox transactionnel, scheduler lease multi-dialecte, keys HKDF + rotation, lifecycle GC, tenancy ContextVar + search_path prouvé, fail-closed cohérent, yamlio CSafeLoader, redaction secrets dans logs, sqlexec (tables validées par regex).

## Couverture de l'audit

**Lu en entier** : sandbox, security, runtime, api, tenancy, events, middlewares, services critiques, sqlexec, marketplace, extensions, xworker, cache, database manager.

**Non lu en profondeur** : `observability/*` internes, `services/database/adapters/{sql,async_sql,mongodb,redis}` + `migrations.py`, `cache/backends/{memory,tiered}`, `registry/*`, `configurations/{sections,helper}`, `sdk/{decorators,routers,mixin,adapter}`, `api/{proto,versioning,middleware,middlewares/*}`, `kernel/context.py`, scanner C++ `scanner_core`.
