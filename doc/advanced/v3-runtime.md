---
title: V3 Native Runtime
description: Architecture cible, état et documentation de conception du runtime distribué XCore V3.
icon: material/lan
---

# XCore V3 Native Runtime

XCore V3 vise à étendre le runtime de plugins mono-processus vers une plateforme d'exécution distribuée. **Il ne s'agit pas de réécrire XCore en Rust** : Python reste le plan de contrôle et l'API programmable des plugins; Rust doit fournir le runtime d'exécution, l'IPC, le routage et le transport natifs.

!!! warning "État de la livraison"
    Au 31 décembre 2026, V3 est en **conception, plus l'enveloppe de référence**. Une seule pièce est écrite — l'enveloppe logique versionnée, décrite ci-dessous, et elle n'est pas branchée. Tout le reste est absent : pas de crate Rust, pas de chaîne de compilation native, pas de transport cluster. Les appels distants, la fédération et XBus distribué ne sont pas implémentés.

!!! info "V3 est une option d'installation, pas la suite de V2"
    Décision du 31 décembre 2026 (ADR-029) : V3 sera livrée comme **extension installable à la demande**, et `XCoreRuntime` reste sur la ligne `2.x` avec des mises à jour régulières. Un déploiement mono-serveur n'installe, ne charge et ne paie rien de la couche distribuée. Le chemin Python n'est pas un repli temporaire : c'est le chemin par défaut, définitivement. L'extra d'installation n'existera pas tant que la distribution native n'est pas publiée.

## Architecture cible

```mermaid
flowchart LR
    subgraph Python[Plan de contrôle Python]
        Plugins[Plugins et SDK]
        Kernel[Kernel, permissions et tenancy]
        API[API, intégrations et orchestration]
    end
    subgraph Native[Runtime natif Rust]
        IPC[IPC et sérialisation]
        Router[Routage et fédération]
        Events[Événements et résilience]
        Transport[Transport inter-nœuds]
    end
    Plugins --> IPC
    Kernel --> IPC
    API --> Plugins
    IPC --> Router --> Transport
    IPC --> Events
```

Les plugins conservent leurs abstractions comme `ctx.ipc.call(...)` et l'API d'événements; le runtime doit résoudre si le destinataire ou le topic est local ou distant. Les nœuds distribuent les appels et événements avec le tenant authentifié comme métadonnée de sécurité.

## Protocole : l'enveloppe logique versionnée

C'est la seule pièce de V3 déjà écrite. Avant qu'un codec filaire ou un transport existe, Python et Rust doivent échanger **la même structure** : c'est l'enveloppe arrêtée par ADR-005, dont `xcore/kernel/protocol/envelope.py` est l'implémentation Python de **référence** (bibliothèque standard seule, aucune dépendance XCore).

```json
{
  "protocol_version": 1,
  "kind": "request",
  "request_id": "a7f3c1",
  "source": {"node_id": "node-a"},
  "target": {"plugin": "inventory", "action": "reserve"},
  "deadline_unix_ms": 1767225600000,
  "tenant_id": "acme",
  "trace_context": {"traceparent": "00-…-01"},
  "payload": {"sku": "X-12", "qty": 2}
}
```

Genres : `request`, `response`, `error`, `cancel` — `event` viendra avec les événements distribués, dans une nouvelle version. `deadline_unix_ms` est l'échéance absolue ; `0` ou absent signifie « pas d'échéance ». Un champ étranger au genre du message est ignoré, et un membre inconnu l'est aussi : **tout ajout qu'un destinataire doit comprendre impose une nouvelle `protocol_version`**.

**JSON strict** — un message que deux analyseurs pourraient lire différemment est refusé : UTF-8 invalide, `NaN`/`Infinity`, demi-couple d'échappement, plus de 512 Kio, plus de 64 niveaux d'imbrication, ou un nom de membre en double dans l'en-tête (un routeur et un destinataire ne doivent jamais y lire deux `tenant_id` différents). Dans `payload`, que le runtime n'interprète pas, la dernière occurrence d'un nom l'emporte — c'est ce qui permet de transporter une charge utile sans la reconstruire.

**Corpus commun** `tests/fixtures/envelope/` : 283 messages à décoder (73 acceptés, 210 refusés), 24 enveloppes à émettre et 7 comparaisons d'échéance, en JSON lisible par n'importe quel langage. Le futur codec Rust devra rendre le même verdict cas par cas ; **une règle change dans le corpus d'abord**, puis dans le code.

!!! warning "Ce que ce statut ne dit pas"
    L'enveloppe **n'est pas branchée** : aucun message ne circule sous cette forme, et le format du canal IPC sandbox est inchangé. La brancher telle quelle ralentirait le chemin par défaut de V2 — le codec strict coûte ×3 à l'encodage et ×5 au décodage d'un petit message face au format actuel — donc son branchement attend soit un chemin de forme canonique, soit le codec natif, et sera mesuré avant/après. Le module n'est pas une API publique stable : un plugin ne doit pas l'importer aujourd'hui. Restent ouverts : le **codec et le transport filaire** (ADR-006) et le **format de la version de protocole** (ADR-025) — `protocol_version: 1` est provisoire. L'enveloppe logique n'est pas le protocole réseau.

## Pourquoi Rust

V2 est un runtime mono-processus : une seule instance, un interpréteur Python partagé (GIL), un bus d'événements local et une isolation tenant locale. V3 doit dépasser le processus unique (montée en charge horizontale, communication inter-nœuds, isolation de panne, résilience de transport). Le plan d'exécution qui franchit cette limite est confié à Rust pour des raisons précises :

- concurrence réelle sans GIL et I/O asynchrone pour le transport et les files ;
- latence prévisible et mémoire bornée, sans pauses de ramasse-miettes ni files non bornées ;
- sûreté mémoire sans gestion manuelle, `unsafe` isolé ;
- sérialisation binaire à faible allocation et gestion de connexions ;
- petite frontière stable via PyO3, sans exposer Rust aux plugins.

Ce n'est pas une réécriture : **Python décide quoi exécuter, Rust détermine comment l'appel est acheminé et exécuté**. L'extension native reste optionnelle et le chemin Python reste le chemin par défaut ; aucun gain de performance n'est revendiqué sans mesure sur des parcours équivalents.

## Ce qui change pour un plugin

Rien dans l'API. Un plugin XCore reste un plugin Python qui parle au SDK : `plugin.yaml`, `TrustedBase`/`BasePlugin`, `handle()`, décorateurs SDK et appels `ctx.ipc.call(...)` conservent leur sens, que la cible soit locale, sandboxée ou sur un autre nœud. Les règles à respecter dès maintenant pour être prêt (payloads JSON uniquement, ne jamais lire le tenant depuis le payload, handlers idempotents, rester borné, ne pas dépendre du transport) sont détaillées dans le document de conception.

## État de la roadmap

La progression suit sept phases : Native Core, IPC local, transport, fédération, événements distribués, résilience, puis durcissement production. **Aucune phase n'est datée**, et aucune ne retire le chemin Python ni ne clôt la maintenance de la ligne `2.x` (ADR-029). V3 ne sera considérée comme complète qu'après authentification des nœuds, propagation tenant inter-nœuds, compatibilité des plugins, tests d'intégration et de panne, chaos tests, observabilité et validation de charge.

## Documentation de conception

Trois documents, dans le dépôt :

- [Spécification normative `V3_NATIVE_RUNTIME_SPEC.md`](https://github.com/traoreera/xcore/blob/main/roadmap/V3_NATIVE_RUNTIME_SPEC.md) — source de l'intention de la cible.
- [`V3_DESIGN.md`](https://github.com/traoreera/xcore/blob/main/roadmap/V3_DESIGN.md) — pourquoi V3 et pourquoi Rust, architecture, frontière Python↔Rust, sémantique distribuée, sécurité, modèle de menaces, compatibilité des plugins.
- [`V3_DECISIONS.md`](https://github.com/traoreera/xcore/blob/main/roadmap/V3_DECISIONS.md) — registre ADR, écarts assumés vs spécification, questions ouvertes par phase, critères de sortie, référence de performance.

Voir aussi la [roadmap de progression](https://github.com/traoreera/xcore/blob/main/roadmap/ROADMAP_PROGRESS.md). Ces documents sont des propositions de cadrage, pas des contrats de production déjà figés.
