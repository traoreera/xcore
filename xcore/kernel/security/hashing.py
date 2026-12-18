from __future__ import annotations

import fnmatch
import hashlib
import hmac
from pathlib import Path

SECURITY_IGNORE = {
    "__pycache__",
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".DS_Store",
}

SUFFIX_IGNORE = {
    ".pyc",
    ".pyo",
    ".py.class",
}

PATTERNS_IGNORE = [
    "*.log",  # Exemple de motif pour ignorer tous les fichiers .log
    "*.tmp",  # Ignorer tous les fichiers .tmp
    "temp/**/*",  # Ignorer le dossier temp et son contenu
    "*.md",
]


def __should_ignore(path: Path, root: Path) -> bool:
    """Détermine si un fichier ou un dossier doit être ignoré."""

    rel = path.relative_to(root)
    if any(part in SECURITY_IGNORE for part in rel.parts) or path.name.startswith("."):
        return True

    if path.suffix in SUFFIX_IGNORE:
        return True

    if path.is_symlink():
        return True

    # Vérifier les motifs de fichiers à ignorer
    if any(fnmatch.fnmatch(str(path), pattern) for pattern in PATTERNS_IGNORE):
        return True

    return False


def hash_file(path: Path, algorithm: str = "sha256") -> str:
    """Retourne le hash hex d'un fichier."""
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        while chunk := f.read(8192):
            h.update(chunk)
    return h.hexdigest()


def hash_dir(directory: Path, algorithm: str = "sha256") -> str:
    """Hash déterministe de tous les fichiers d'un dossier (ordre alphabétique).

    ⚠ Empreinte « de confort », PAS une garantie d'intégrité : seuls les noms
    de fichiers (pas leur chemin) sont hachés, et `.pyc`, fichiers cachés,
    `*.md`, `*.log`, `*.tmp` sont ignorés. Déplacer un fichier, ou remplacer
    un bytecode importable, ne la change pas. Conservée telle quelle pour la
    compatibilité des empreintes déjà émises ; pour vérifier qu'un code est
    exactement celui qui a été validé, utiliser `hash_tree`.
    """
    h = hashlib.new(algorithm)
    for path in sorted(directory.rglob("*")):
        if __should_ignore(path, directory):
            continue
        if path.is_file():
            h.update(path.name.encode())
            h.update(hash_file(path, algorithm).encode())
    return h.hexdigest()


# ─── Empreinte stricte d'un arbre de fichiers ───────────────────────────────

TREE_PREFIX = "tree1-sha256:"
_TREE_SKIP_DIRS = frozenset({".git"})


def _tree_entries(directory: Path):
    """(chemin relatif POSIX, Path) de chaque entrée, triés par chemin relatif.

    Seul le dossier `.git` est exclu (métadonnées du dépôt, absentes d'une
    archive GitHub). Tout le reste compte, y compris `__pycache__`, `.pyc` et
    les fichiers cachés : un bytecode « unchecked-hash » (PEP 552) ou un
    `.pyc` sans source sont importés par Python, donc exécutables.
    """
    root = Path(directory)
    entries = []
    stack = [root]
    while stack:
        current = stack.pop()
        for child in current.iterdir():
            rel = child.relative_to(root).as_posix()
            if child.is_symlink():
                entries.append((rel, child))
            elif child.is_dir():
                if child.name not in _TREE_SKIP_DIRS:
                    stack.append(child)
            else:
                entries.append((rel, child))
    entries.sort(key=lambda e: e[0].encode("utf-8"))
    return entries


def hash_tree(directory: Path) -> str:
    """Empreinte d'intégrité d'un dossier : `tree1-sha256:<hex>`.

    Couvre le chemin relatif ET le contenu de chaque fichier (aucun fichier
    ignoré hormis `.git/`). Un lien symbolique est haché par sa cible
    déclarée, sans être suivi. Chaque champ est préfixé par sa longueur :
    aucune ambiguïté entre « a/bc » + « d » et « a/b » + « cd ».

    Le préfixe nomme l'algorithme, pour qu'une empreinte stockée dise
    elle-même comment la recalculer (voir `verify_tree`).
    """
    h = hashlib.sha256(b"xcore-tree-v1\0")
    for rel, path in _tree_entries(Path(directory)):
        rel_b = rel.encode("utf-8")
        if path.is_symlink():
            kind, payload = b"L", str(path.readlink()).encode("utf-8")
        else:
            kind, payload = b"F", bytes.fromhex(hash_file(path, "sha256"))
        h.update(kind)
        h.update(len(rel_b).to_bytes(4, "big"))
        h.update(rel_b)
        h.update(len(payload).to_bytes(4, "big"))
        h.update(payload)
    return TREE_PREFIX + h.hexdigest()


def is_strict_fingerprint(value: str | None) -> bool:
    return bool(value) and value.startswith(TREE_PREFIX)


def verify_tree(directory: Path, expected: str) -> bool:
    """Compare l'empreinte de `directory` à `expected` en temps constant.

    `expected` préfixé `tree1-sha256:` → `hash_tree` ; sans préfixe → empreinte
    héritée `hash_dir` (faible, voir sa docstring), acceptée pour les
    artefacts émis avant `hash_tree`.
    """
    if is_strict_fingerprint(expected):
        actual = hash_tree(directory)
    else:
        actual = hash_dir(directory, "sha256")
    return hmac.compare_digest(actual, expected)


def hmac_sign(data: bytes, secret: bytes) -> str:
    """HMAC-SHA256 sur des données brutes."""
    return hmac.new(secret, data, hashlib.sha256).hexdigest()


def hmac_verify(data: bytes, secret: bytes, digest: str) -> bool:
    """Vérifie un HMAC-SHA256 en temps constant."""
    expected = hmac_sign(data, secret)
    return hmac.compare_digest(expected, digest)
