# Proposition — Agent edge de fédération en Go (`xcore-edge`)

**Statut : proposition à valider** — document de discussion, pas (encore) intégré à `V3_NATIVE_RUNTIME_SPEC.md`.

---

## 1. Le problème

Un projet XCore se déploie avec ses plugins sur un cluster. Plus tard, on veut ajouter des plugins **hébergés ailleurs** — un autre cluster, un VPS client, un site edge — et les consommer comme s'ils étaient locaux.

Aujourd'hui (V2), il n'y a pas de mécanisme : le plugin distant n'est qu'un service HTTP externe, et on perd `ctx.ipc.call`, la propagation du tenant, le tracing unifié et les permissions.

V3 répond à ce besoin via la fédération (`FederatedHandler`, static federation, inter-node routing — spec §12–§14, §26). Mais la spec actuelle prévoit **Rust pour tout le plan de données natif** — ce qui pose un problème pratique :

> Tous les sites qui hébergent des plugins ne peuvent pas faire tourner la stack complète Python + Rust.

## 2. La proposition

Un composant séparé, **`xcore-edge`**, écrit en **Go** :

| Composant | Langage | Rôle |
|---|---|---|
| `xcore-runtime` | Rust | Plan de données core sur les nœuds XCore : cluster membership, transport, routing, XBus distribué, circuit breaker, failover, backpressure |
| `xcore-edge` | Go | Agent de fédération pour sites edge/distants : identité nœud, enrôlement, endpoint protocole filaire, passerelle vers le cluster |

### Pourquoi Go pour l'agent edge

- **Déployabilité** — un binaire Go statique tourne sur n'importe quel VPS ou container, sans toolchain Python ni Rust. C'est exactement la contrainte qui motive `xcore-agent` dans `DEPLOYMENT_PLAN.md`.
- **Blast radius** — l'agent edge est le composant le plus exposé à des réseaux non fiables ; une base petite et sans dépendances limite ce qu'une compromission peut atteindre.
- **Séparation des rôles** — Rust garde le plan de données performance-critical ; Go prend le rôle de passerelle WAN où la simplicité opérationnelle prime sur le débit.

## 3. Frontière de responsabilité (important)

`xcore-edge` est une **passerelle de fédération, pas un runtime de plugins** :

- ❌ n'exécute PAS de plugins Python — les plugins tournent toujours sur des nœuds XCore ;
- ❌ ne prend PAS de décisions de routage — le runtime Rust reste la source de vérité (résolution de cible, circuit breaker, failover) ;
- ❌ ne stocke PAS de données tenant — il propage le contexte tenant (§9 de la spec) de façon opaque.

Côté appelant, rien ne change : `ctx.ipc.call(target="payment", action="charge", ...)` fonctionne pareil que la cible soit locale, sur un autre nœud du cluster, ou derrière un edge agent.

## 4. Responsabilités de l'agent

- Identité nœud et enrôlement (credentials mTLS, révocation — même esprit que l'enrôlement `xcore-agent` du DEPLOYMENT_PLAN) ;
- Endpoint du protocole filaire V3 (§15) côté appelants edge ;
- Gestion des sessions/connexions vers les nœuds du cluster ;
- Heartbeat et health reporting vers la couche membership (§11) ;
- Buffering borné et backpressure vers le cluster (§22) ;
- Propagation opaque du contexte trace (§24) et tenant (§9).

## 5. Compatibilité protocole

L'agent DOIT parler le même protocole filaire versionné que `xcore-runtime` (§15, §33) — négociation de version à l'enrôlement, rejet explicite des versions incompatibles.

Côté authentification de message : réutiliser le pattern déjà implémenté pour l'IPC sandbox (PR #327) — `ipc_id` + `ipc_token` par message, écho obligatoire, lignes forgées ignorées. En scope cluster : credential par nœud délivré à l'enrôlement + IDs de corrélation par message. Les frames non authentifiées sont droppées avant le router.

## 6. Structure de repo envisagée

```text
edge/
└── xcore-edge/          # Go
    ├── go.mod
    ├── cmd/
    └── internal/
```

(à côté de `native/xcore-runtime/` dans le layout proposé par la spec §34)

## 7. Ce que ça débloque

- Plugins sur VPS clients / clusters tiers sans stack complète — le scénario "j'ai déployé mon projet, je veux ajouter un plugin qui vit ailleurs" ;
- Distribution de plugins tiers sans les obliger à migrer toute leur infra ;
- Edge computing : agents légers chez le client final.

## 8. Points à trancher

1. **Go vs Rust pour l'agent** — la spec actuelle dit Rust partout ; cette proposition introduit Go comme exception assumée pour l'edge.
2. **Convergence avec `xcore-agent` (DEPLOYMENT_PLAN)** — les deux agents vivent sur les VPS clients : agent de déploiement (`.xdeploy`) et agent de fédération. Même binaire Go en deux modes, ou deux composants ?
3. **Emplacement** — `edge/xcore-edge/` dans le repo xcore, ou repo séparé ?
4. **Phase** — la spec place la fédération en Phase 4 ; l'agent edge peut-il arriver en PoC plus tôt, ou dépend-il du protocole filaire (§15) finalisé ?

---

*Document préparé pour discussion — aucune ligne de la spec V3 n'a été modifiée.*
