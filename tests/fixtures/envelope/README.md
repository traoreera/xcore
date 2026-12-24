# Corpus commun de l'enveloppe (V3, ADR-005)

`corpus.json` est la référence commune des implémentations de l'enveloppe logique
versionnée : celle de Python (`xcore/kernel/protocol/envelope.py`) aujourd'hui,
celle de Rust demain. Une implémentation est conforme quand elle rend, pour chaque
cas, le verdict écrit ici.

**Une règle change dans le corpus d'abord.** On ajoute ou on corrige le cas, puis
on aligne les implémentations — jamais l'inverse. Les attentes ont été posées à la
main, pas recopiées de ce que rend une implémentation.

Le fichier est du JSON ordinaire, lisible par n'importe quel langage, sans
dépendance à Python.

## Contenu

| Clé | Contenu |
| :--- | :--- |
| `corpus_format` | Version de CE format de fichier (`1`). |
| `protocol_version` | Version de l'enveloppe couverte (`1`). |
| `limits` | Les limites, en clair (taille, profondeur, longueurs). |
| `kinds`, `error_codes`, `reasons` | Les trois listes fermées du protocole. |
| `decode` | Messages à décoder, acceptés ou refusés. |
| `encode` | Enveloppes à émettre, acceptées ou refusées. |
| `deadline` | Comparaisons d'une échéance à une heure. |

## Cas de décodage

```json
{"name": "duplicate_tenant_id",
 "wire": "{\"protocol_version\":1, … ,\"tenant_id\":\"b\"}",
 "reject": {"reason": "duplicate_field", "field": "tenant_id"}}
```

- `name` — unique dans la section.
- `wire` — les octets du message. Soit une chaîne (encodée en UTF-8), soit une
  liste de morceaux mis bout à bout :
  - une chaîne : ses octets UTF-8 ;
  - `{"repeat": "[", "times": 62}` : la chaîne répétée ;
  - `{"hex": "c328"}` : des octets bruts — pour ce qui n'est pas de l'UTF-8 valide.
- puis **l'un des deux** :
  - `accept` — l'enveloppe attendue, sous **forme normalisée** (ci-dessous) ;
  - `reject` — `reason` : la raison attendue, ou une liste quand le message cumule
    deux défauts et que l'ordre des contrôles n'est pas imposé ; `field`
    (facultatif) : le champ en cause, en notation pointée (`target.action`).
    Quand `field` est absent, il n'est pas comparé.

Deux variantes pour la charge utile d'un cas accepté :

- `payload_wire` — la charge utile attendue, donnée en morceaux comme `wire`
  (évite d'écrire deux fois un gros contenu) : à analyser comme du JSON, puis à
  comparer à la charge utile décodée ;
- `payload_opaque: true` — la charge utile est acceptée mais sa valeur n'est pas
  comparée (nombres dont la représentation dépend du langage : `1e400`, entiers
  au-delà de 64 bits).

### Forme normalisée

Tous les champs du genre du message, dans leur forme imbriquée ; un champ absent
vaut `null`, une échéance absente vaut `0` :

```json
{"protocol_version": 1, "kind": "request", "request_id": "r1",
 "source": {"node_id": null, "plugin": null},
 "trace_context": {"traceparent": null, "tracestate": null},
 "target": {"plugin": "inventory", "action": "reserve"},
 "deadline_unix_ms": 0, "tenant_id": null,
 "payload": {}}
```

| Genre | Champs en plus de `protocol_version`, `kind`, `request_id`, `source`, `trace_context` |
| :--- | :--- |
| `request` | `target`, `deadline_unix_ms`, `tenant_id`, `payload` |
| `response` | `payload` |
| `error` | `error` (`code`, `message`) |
| `cancel` | aucun |

## Cas d'encodage

`envelope` est une forme normalisée (avec `payload_wire` au besoin). Avec
`accept: true`, l'enveloppe doit pouvoir être émise, et ce qui est émis doit se
décoder vers la même forme normalisée. **Les octets émis ne sont pas imposés** :
l'ordre des membres et les échappements restent libres. Avec `reject`,
l'émission doit être refusée pour la raison donnée.

## Cas d'échéance

`expired` est le résultat attendu pour `deadline_unix_ms` comparé à
`now_unix_ms` : une échéance est atteinte quand `now >= deadline`, et `0` signifie
« pas d'échéance ».

## Les règles que le corpus fixe

Un message est refusé — code stable `invalid_argument` — pour l'une de ces sept
raisons :

| Raison | Quand |
| :--- | :--- |
| `too_large` | Plus de 524 288 octets. |
| `malformed` | Pas un unique objet JSON strict (voir plus bas). |
| `too_deep` | Plus de 64 niveaux d'imbrication ; l'enveloppe est le niveau 1, `payload` le niveau 2. |
| `duplicate_field` | Un nom en double dans l'enveloppe ou dans `source`, `target`, `trace_context`, `error`. |
| `unsupported_version` | `protocol_version` est un entier autre que `1`. |
| `missing_field` | Un champ obligatoire du genre est absent. |
| `invalid_field` | Un champ a un type ou une valeur hors de ce que le protocole permet. |

JSON strict, au sens de la RFC 8259 et sans ses zones grises :

- UTF-8 valide, sans BOM ; un seul objet, avec au plus des blancs JSON autour ;
- pas de `NaN`, `Infinity`, `-Infinity`, ni commentaire, ni virgule finale ;
- pas de demi-couple : un échappement `\uD800`–`\uDBFF` doit être suivi d'un
  `\uDC00`–`\uDFFF`, et ce dernier ne peut pas venir seul — où que ce soit,
  charge utile et noms de membres compris ;
- **en-tête** : un nom en double y est refusé. Un routeur et un destinataire ne
  doivent jamais lire deux `tenant_id` différents dans le même message ;
- **charge utile** : le runtime ne l'interprète pas. Un nom en double y est
  admis et la dernière occurrence l'emporte ; les nombres n'y sont contrôlés que
  dans leur syntaxe.

Champs :

- un membre inconnu est ignoré, de même qu'un champ qui n'appartient pas au
  genre du message. Conséquence : ce qu'un destinataire DOIT comprendre ne
  s'ajoute que par une nouvelle `protocol_version` ;
- `null` vaut « absent » pour un champ facultatif, jamais pour un champ
  obligatoire ;
- `request_id` : 1 à 64 caractères parmi `A-Z a-z 0-9 . _ : -` ;
- noms (`target.plugin`, `target.action`, `source.node_id`, `source.plugin`,
  `tenant_id`) : 1 à 128 caractères Unicode, sans caractère de contrôle
  (U+0000–U+001F, U+007F–U+009F) ;
- `trace_context.traceparent`, `trace_context.tracestate` : chaînes de 512
  caractères au plus ; `error.message` : 1 024 au plus ;
- `deadline_unix_ms` : entier de `0` à 2^53 − 1 (écrit sans fraction ni
  exposant) ;
- `payload` : un objet, obligatoire pour `request` et `response` ;
- `error.code` : l'un des huit codes de `error_codes`.

Les longueurs se comptent en caractères Unicode (points de code) de la valeur
décodée : ni en octets, ni en unités UTF-16, ni sur le texte tel qu'il est écrit
(`\ud83d\ude00` est UN caractère).

Le fichier lui-même est en ASCII : tout caractère non ASCII y est écrit en
échappement `\uXXXX`. Aucune chaîne du fichier ne contient de demi-couple isolé —
les messages qui en portent un l'écrivent avec une barre échappée (`\\ud800`),
si bien que le corpus se lit avec un analyseur JSON strict.

## Ordre des contrôles

Les contrôles d'analyse (`too_large`, `malformed`, `too_deep`,
`duplicate_field`) passent avant ceux des champs. Parmi les champs :
`protocol_version`, puis `kind`, puis `request_id`, puis les champs du genre,
puis `source` et `trace_context`. Un message qui porte une version inconnue est
donc refusé pour `unsupported_version` quel que soit le reste de son contenu.

Quand un message cumule deux défauts d'analyse, le corpus donne la liste des
raisons admises plutôt que d'imposer un ordre entre elles.

## Ce que la version 1 ne fixe pas

Hors corpus, à trancher (dans le corpus) si un cas réel se présente :

- `-0` pour un entier de l'en-tête (`protocol_version`, `deadline_unix_ms`) ;
- un nombre écrit sur plus de 1 000 caractères.

## Rejouer le corpus

```bash
poetry run pytest tests/unit/kernel/test_envelope.py -q
```

Ce fichier de tests rejoue le corpus, le confronte à un second analyseur écrit
indépendamment (caractère par caractère, sans les optimisations du module), puis
compare les deux sur des messages tirés au hasard et abîmés.
