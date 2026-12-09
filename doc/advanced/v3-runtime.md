---
title: V3 Native Runtime
description: Architecture cible, état et documentation de conception du runtime distribué XCore V3.
icon: material/lan
---

# XCore V3 Native Runtime

XCore V3 vise à étendre le runtime de plugins mono-processus vers une plateforme d'exécution distribuée. **Il ne s'agit pas de réécrire XCore en Rust** : Python reste le plan de contrôle et l'API programmable des plugins; Rust doit fournir le runtime d'exécution, l'IPC, le routage et le transport natifs.

!!! warning "État de la livraison"
    Au 9 décembre 2026, V3 est en **conception uniquement**. Aucun code V3 n'existe dans le dépôt : pas de crate Rust, pas de chaîne de compilation native, pas de transport cluster. Les appels distants, la fédération et XBus distribué ne sont pas implémentés. La fenêtre de maintenance V2 se poursuit jusqu'au 31 décembre 2026; l'implémentation de la Phase 1 est planifiée après sa clôture.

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

## Pourquoi Rust

V2 est un runtime mono-processus : une seule instance, un interpréteur Python partagé (GIL), un bus d'événements local et une isolation tenant locale. V3 doit dépasser le processus unique (montée en charge horizontale, communication inter-nœuds, isolation de panne, résilience de transport). Le plan d'exécution qui franchit cette limite est confié à Rust pour des raisons précises :

- concurrence réelle sans GIL et I/O asynchrone pour le transport et les files ;
- latence prévisible et mémoire bornée, sans pauses de ramasse-miettes ni files non bornées ;
- sûreté mémoire sans gestion manuelle, `unsafe` isolé ;
- sérialisation binaire à faible allocation et gestion de connexions ;
- petite frontière stable via PyO3, sans exposer Rust aux plugins.

Ce n'est pas une réécriture : **Python décide quoi exécuter, Rust détermine comment l'appel est acheminé et exécuté**. L'extension native restera optionnelle et le fallback Python est conservé ; aucun gain de performance n'est revendiqué sans mesure sur des parcours équivalents.

## Ce qui change pour un plugin

Rien dans l'API. Un plugin XCore reste un plugin Python qui parle au SDK : `plugin.yaml`, `TrustedBase`/`BasePlugin`, `handle()`, décorateurs SDK et appels `ctx.ipc.call(...)` conservent leur sens, que la cible soit locale, sandboxée ou sur un autre nœud. Les règles à respecter dès maintenant pour être prêt (payloads JSON uniquement, ne jamais lire le tenant depuis le payload, handlers idempotents, rester borné, ne pas dépendre du transport) sont détaillées dans le document de conception.

## État de la roadmap

La progression suit sept phases : Native Core, IPC local, transport, fédération, événements distribués, résilience, puis durcissement production. **Aucune phase au-delà de la Phase 1 n'est datée.** V3 ne sera considérée comme complète qu'après authentification des nœuds, propagation tenant inter-nœuds, compatibilité des plugins, tests d'intégration et de panne, chaos tests, observabilité et validation de charge.

## Documentation de conception

Trois documents, dans le dépôt :

- [Spécification normative `V3_NATIVE_RUNTIME_SPEC.md`](https://github.com/traoreera/xcore/blob/main/roadmap/V3_NATIVE_RUNTIME_SPEC.md) — source de l'intention de la cible.
- [`V3_DESIGN.md`](https://github.com/traoreera/xcore/blob/main/roadmap/V3_DESIGN.md) — pourquoi V3 et pourquoi Rust, architecture, frontière Python↔Rust, sémantique distribuée, sécurité, modèle de menaces, compatibilité des plugins.
- [`V3_DECISIONS.md`](https://github.com/traoreera/xcore/blob/main/roadmap/V3_DECISIONS.md) — registre ADR, écarts assumés vs spécification, questions ouvertes par phase, critères de sortie, référence de performance.

Voir aussi la [roadmap de progression](https://github.com/traoreera/xcore/blob/main/roadmap/ROADMAP_PROGRESS.md). Ces documents sont des propositions de cadrage, pas des contrats de production déjà figés.
