"""
validation.py — Validation des manifestes et scan AST des plugins.

Scan des imports : C++ (scanner_core) avec fallback Python pur.
  - ImportClassifier C++ : O(1) pour forbidden/allowed, I/O multithread.
  - Fallback Python      : même logique, activé si le .so n'est pas compilé.

Correctifs manifeste :
  - allowed_imports peut contenir des noms de symboles (UTC, UUID, Mapped…) :
    ils sont silencieusement ignorés — seuls les noms de modules comptent.
  - Les modules locaux (src/) sont auto-détectés et jamais signalés.
  - Les wildcards (sqlalchemy.*, schemas.*) sont correctement résolus.
"""

from __future__ import annotations

import ast
import json
import os
import re
from collections import deque
from pathlib import Path

from ...sdk.plugin_base import PluginDependency
from .section import (
    DEFAULT_ALLOWED,
    DEFAULT_FORBIDDEN,
    FORBIDDEN_ATTRIBUTES,
    FORBIDDEN_BUILTINS,
    ScanResult,
    _SimpleManifest,
)

# ── Chargement de l'extension C++ (optionnel) ────────────────
# 1. Package publié `xscanner` (pip install xscanner / XCoreRuntime[cpp])
#    -> module top-level `scanner_core`.
# 2. Fallback build local en place (`python setup.py build_ext --inplace`
#    dans ce dossier) -> import relatif.
# 3. Sinon, implémentation Python pure (voir plus bas).

try:
    from scanner_core import ImportClassifier as _CppClassifier  # type: ignore

    _CPP_AVAILABLE = True
except ImportError:
    try:
        from .scanner_core import ImportClassifier as _CppClassifier  # type: ignore

        _CPP_AVAILABLE = True
    except ImportError:
        _CppClassifier = None
        _CPP_AVAILABLE = False

# ─────────────────────────────────────────────────────────────
# Manifest
# ─────────────────────────────────────────────────────────────


class ManifestError(Exception):
    pass


class FrameworkVersionError(Exception):
    pass


_ENV_VAR_RE = re.compile(r"^\$\{(.+)\}$")

# Détecte un "vrai" nom de module Python :
#   - commence par une minuscule ou un underscore
#   - ne contient pas de majuscule seule (UTC, UUID, Mapped…)
# On l'utilise pour filtrer les symboles/classes dans allowed_imports.
_MODULE_NAME_RE = re.compile(r"^[a-z_][\w]*(?:\.[\w]+)*(?:\.\*)?$")


def _looks_like_module(name: str) -> bool:
    """
    Retourne True si `name` ressemble à un module Python importable.

    Règle simple : commence par une minuscule ou un underscore.
    Rejette les noms de classe/symbole purs (UTC, UUID, TokenVerifyRequest…).
    Accepte les wildcards (sqlalchemy.*, schemas.*).
    """
    return bool(_MODULE_NAME_RE.match(name))


def _resolve_env(value: str, dotenv_vals: dict | None = None) -> str:
    m = _ENV_VAR_RE.match(str(value))
    if not m:
        return str(value)
    var = m.group(1)
    # L'environnement du kernel prime ; le .env du plugin ne sert que de
    # fallback — comme load_dotenv(override=False) le faisait via os.environ,
    # mais sans polluer l'environnement global du process.
    resolved = os.environ.get(var)
    if resolved is None and dotenv_vals:
        resolved = dotenv_vals.get(var)
    if resolved is None:
        raise ManifestError(
            f"Variable d'environnement '{var}' absente de l'environnement."
        )
    return resolved


class ManifestValidator:
    """Charge, valide et parse un manifeste plugin.yaml / plugin.json."""

    def load_and_validate(self, plugin_dir: Path):
        from xcore import __version__

        from ..api import ExecutionMode, check_compatibility

        plugin_dir = Path(plugin_dir).resolve()
        raw = self._read_raw(plugin_dir)

        for field_name in ("name", "version"):
            if not raw.get(field_name):
                raise ManifestError(f"Champ obligatoire manquant : '{field_name}'")

        validate_version = check_compatibility(
            raw.get("framework_version", f"=={__version__}"), __version__
        )

        # Fail-closed : un plugin qui ne déclare pas execution_mode obtient le
        # mode le plus restrictif (sandboxed), pas un accès in-process complet.
        raw_mode = raw.get("execution_mode", "sandboxed").lower()
        try:
            mode = ExecutionMode(raw_mode)
        except ValueError as e:
            raise ManifestError(
                f"execution_mode invalide : {raw_mode!r}. "
                f"Valeurs : {[m.value for m in ExecutionMode]}"
            ) from e

        dotenv_vals = self._load_dotenv_values(raw.get("envconfiguration"), plugin_dir)
        resolved_env = {
            k: _resolve_env(v, dotenv_vals) for k, v in raw.get("env", {}).items()
        }

        requires_raw = raw.get("requires", []) or []
        if not isinstance(requires_raw, list):
            raise ManifestError("'requires' doit être une liste")

        requires = []
        for dep in requires_raw:
            try:
                requires.append(PluginDependency.from_raw(dep))
            except ValueError as e:
                raise ManifestError(f"Dépendance invalide: {e}") from e

        try:
            manifest = _build_manifest(raw, mode, resolved_env, requires, plugin_dir)
        except ValueError as e:
            # requires_services / provides_services mal formés (#311)
            raise ManifestError(f"Contrat de services invalide: {e}") from e
        return manifest, validate_version, __version__

    def _read_raw(self, plugin_dir: Path) -> dict:
        for fname, loader in [("plugin.yaml", self._yaml), ("plugin.json", self._json)]:
            p = plugin_dir / fname
            if p.exists():
                return loader(p)
        raise ManifestError(f"Aucun manifeste dans {plugin_dir}")

    @staticmethod
    def _yaml(path: Path) -> dict:
        try:
            from ..yamlio import safe_load  # type: ignore

            with open(path, encoding="utf-8") as f:
                return safe_load(f) or {}
        except ImportError as e:
            raise ManifestError("pyyaml non installé") from e

    @staticmethod
    def _json(path: Path) -> dict:
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _load_dotenv_values(cfg: dict | None, plugin_dir: Path) -> dict | None:
        """
        Lit le .env du plugin SANS l'injecter dans os.environ : autrefois
        load_dotenv() y écrivait, rendant les variables du plugin visibles
        par le ${VAR} des autres plugins (pollution cross-plugin).
        Retourne le mapping ou None si la feature n'est pas activée.
        """
        if not cfg or not cfg.get("inject", False):
            return None
        env_file = cfg.get("env_file", ".env")
        env_path = (plugin_dir / env_file).resolve()
        if not env_path.is_relative_to(plugin_dir.resolve()):
            raise ManifestError(f"Tentative de traversal via env_file : {env_file!r}")
        if not env_path.exists():
            raise ManifestError(
                f"envconfiguration.inject=true mais '{env_path}' introuvable."
            )
        try:
            from dotenv import dotenv_values
        except ImportError as e:
            raise ManifestError("python-dotenv non installé") from e
        return {k: v for k, v in dotenv_values(env_path).items() if v is not None}


def _build_manifest(raw, mode, resolved_env, requires, plugin_dir):
    try:
        from ...sdk.plugin_base import PluginManifest
    except ImportError:
        return _SimpleManifest(raw, mode, resolved_env, requires, plugin_dir)
    return PluginManifest.from_raw(raw, mode, resolved_env, requires, plugin_dir)


# ─────────────────────────────────────────────────────────────
# Normalisation des allowed_imports du manifeste
# ─────────────────────────────────────────────────────────────


def _parse_allowed_imports(raw_list: list[str]) -> tuple[set[str], list[str]]:
    """
    Sépare la liste `allowed_imports` du manifeste en :
      - exact  : set de modules autorisés en exact  (ex: "sqlalchemy", "uuid")
      - prefixes: liste de préfixes wildcard sans ".*" (ex: "sqlalchemy", "schemas")

    Les entrées qui ressemblent à des noms de classe/symbole (UTC, UUID, Mapped…)
    sont silencieusement ignorées — elles ne correspondent à aucun module source
    et génèreraient des faux positifs si elles étaient passées au scanner.

    Le scanner vérifie uniquement `node.module` (le package source d'un import),
    jamais les symboles importés. Avoir `UTC` dans allowed_imports est donc inutile
    mais inoffensif après ce filtrage.
    """
    exact: set[str] = set()
    prefixes: list[str] = []
    skipped: list[str] = []

    for entry in raw_list:
        entry = entry.strip()
        if not entry:
            continue

        if entry.endswith(".*"):
            prefix = entry[:-2]
            if _looks_like_module(prefix):
                prefixes.append(prefix)
                # "sqlalchemy" couvre aussi "import sqlalchemy"
                exact.add(prefix)
            else:
                skipped.append(entry)
        elif _looks_like_module(entry):
            exact.add(entry)
        else:
            # Symbole / classe → ignoré (ex: UTC, UUID, Mapped, TokenVerifyRequest)
            skipped.append(entry)

    return exact, prefixes, skipped


# ─────────────────────────────────────────────────────────────
# _SecurityVisitor — Utilisé pour les tests unitaires fins
# ─────────────────────────────────────────────────────────────


class _SecurityVisitor(ast.NodeVisitor):
    """
    Visiteur AST pour la validation de sécurité.
    Note : ASTScanner utilise maintenant une approche plus directe pour
    les scans de répertoires complets, mais ce visiteur reste utile pour
    les tests unitaires et les validations fines.
    """

    def __init__(
        self,
        forbidden: set[str],
        allowed: set[str],
        filename: str,
        path: Path,
    ):
        self.forbidden = forbidden
        # Normalise les allowed une seule fois
        self.allowed_exact, self.allowed_prefixes, _ = _parse_allowed_imports(
            list(allowed)
        )
        self.filename = filename
        self.path = path
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.forbidden_builtins = FORBIDDEN_BUILTINS

    def _is_allowed(self, module: str) -> bool:
        if module in self.allowed_exact:
            return True
        root = module.split(".")[0]
        if root in self.allowed_exact:
            return True
        for prefix in self.allowed_prefixes:
            if module == prefix or module.startswith(prefix + "."):
                return True
        return False

    def _check(self, module: str, lineno: int) -> None:
        root = module.split(".")[0]
        loc = f"{self.path}:{lineno}: "
        if root in self.forbidden:
            self.errors.append(loc + f"import interdit — '{module}'")
        elif not self._is_allowed(module):
            self.warnings.append(loc + f"import non whitelisté — '{module}'")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check(alias.name, node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level and node.level > 0:
            return
        if node.module:
            self._check(node.module, node.lineno)
        # Check aliases to catch 'from ... import os' bypasses
        for alias in node.names:
            if alias.name in self.forbidden:
                loc = f"{self.path}:{node.lineno}: "
                self.errors.append(loc + f"import interdit (alias) — '{alias.name}'")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self.forbidden_builtins:
            self.errors.append(
                f"{self.path}:{node.lineno}: built-in interdit : {node.id!r}"
            )
        elif node.id in self.forbidden:
            self.errors.append(
                f"{self.path}:{node.lineno}: accès interdit : {node.id!r}"
            )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in FORBIDDEN_ATTRIBUTES:
            self.errors.append(
                f"{self.path}:{node.lineno}: attribut interdit : {node.attr!r}"
            )
        elif node.attr in self.forbidden:
            self.errors.append(
                f"{self.path}:{node.lineno}: accès interdit via attribut : {node.attr!r}"
            )
        self.generic_visit(node)


# ─────────────────────────────────────────────────────────────
# ASTScanner — orchestration Python + C++
# ─────────────────────────────────────────────────────────────


class ASTScanner:
    """
    Scanner de plugins xcore.

    - Utilise l'extension C++ (scanner_core) si disponible → multithread,
      extraction regex ultra-rapide, sets O(1).
    - Fallback Python pur si le .so n'est pas compilé.
    - Builtin/attribute checks toujours en Python (nécessitent l'AST complet).
    """

    def __init__(
        self,
        extra_forbidden: set[str] | None = None,
        extra_allowed: set[str] | None = None,
    ):
        forbidden_set = DEFAULT_FORBIDDEN | (extra_forbidden or set())
        allowed_raw = DEFAULT_ALLOWED | (extra_allowed or set())

        # Sépare exact vs wildcards une seule fois à la construction
        self._allowed_exact: set[str] = {p for p in allowed_raw if not p.endswith(".*")}
        self._allowed_prefixes: list[str] = [
            p[:-2] for p in allowed_raw if p.endswith(".*")
        ]
        self._forbidden: set[str] = forbidden_set

        # Construit le classificateur C++ si disponible
        if _CPP_AVAILABLE:
            self._cpp = _CppClassifier(
                forbidden=self._forbidden,
                allowed_exact=self._allowed_exact,
                allowed_prefixes=self._allowed_prefixes,
            )
        else:
            self._cpp = None

    # ── Public ───────────────────────────────────────────────

    def scan(
        self,
        plugin_dir: Path,
        whitelist: list[str] | None = None,
        entry_point: str = "src/main.py",
        manifest_allowed_imports: list[str] | None = None,
    ) -> ScanResult:
        """
        Scanne le plugin.

        Parameters
        ----------
        plugin_dir               : répertoire racine du plugin
        whitelist                : modules supplémentaires autorisés (strings brutes)
        entry_point              : chemin relatif de l'entry point
        manifest_allowed_imports : liste brute depuis le manifeste YAML
                                   (peut contenir des symboles, ils seront filtrés)
        """
        result = ScanResult()
        plugin_dir = plugin_dir.resolve()
        entry_path = (plugin_dir / entry_point).resolve()

        if not entry_path.is_relative_to(plugin_dir):
            result.add_error(f"Entry point hors du dossier plugin : {entry_point!r}")
            return result
        if not entry_path.exists():
            result.add_error(f"Entry point introuvable : {entry_point!r}")
            return result

        src_dir = entry_path.parent

        # Un seul parcours de src/ pour les modules locaux ET la liste des fichiers.
        found = list(src_dir.rglob("*.py"))

        # Modules locaux détectés automatiquement depuis src/
        local_modules = _collect_local_modules(src_dir, found)

        # Construction du scanner effectif avec tous les allowed cumulés
        extra_exact: set[str] = set(whitelist or [])
        if manifest_allowed_imports:
            m_exact, m_prefixes, skipped = _parse_allowed_imports(
                manifest_allowed_imports
            )
            if skipped:
                result.add_warning(
                    f"allowed_imports : {len(skipped)} entrée(s) ignorée(s) car ce sont "
                    f"des symboles/classes, pas des modules : {skipped}"
                )
            extra_exact |= m_exact
            # Reconstruit le scanner avec les préfixes du manifeste intégrés
            scanner = ASTScanner(
                extra_forbidden=set(),
                extra_allowed=extra_exact | {f"{p}.*" for p in m_prefixes},
            )
        else:
            scanner = self if not extra_exact else ASTScanner(extra_allowed=extra_exact)

        py_files = sorted(set(found) | {entry_path})
        if not py_files:
            result.add_warning(f"Aucun fichier .py trouvé dans {src_dir}")
            return result

        # ── Scan des imports (C++ ou Python) ─────────────────
        if scanner._cpp is not None:
            cpp_results = scanner._cpp.scan_directory(str(src_dir), local_modules)
            for fr in cpp_results:
                for e in fr.errors:
                    result.add_error(e)
                for w in fr.warnings:
                    result.add_warning(w)
            # ── Vérification builtins/attributs (Python AST) ─────
            # Le scanner C++ ne rapporte pas les erreurs de syntaxe : c'est cette phase, qui
            # parse de toute façon, qui les dit (sans quoi un fichier illisible passait le scan).
            for py_file in py_files:
                _check_builtins_and_attrs(
                    py_file, result, scanner._forbidden, report_unparsable=True
                )
                result.scanned.append(str(py_file.relative_to(plugin_dir)))
            return result

        # ── Repli Python : imports, builtins et attributs en UN passage ──
        # Chaque fichier était lu, analysé (`ast.parse`) et parcouru deux fois : une fois
        # pour les imports, une fois pour les builtins et attributs. Un seul passage relève
        # les deux ; les constats sortent dans le même ordre qu'avant — imports de tous les
        # fichiers d'abord, builtins et attributs ensuite.
        late: list[list[str]] = [
            scanner._scan_file_python(py_file, result, local_modules)
            for py_file in py_files
        ]
        for py_file, errors in zip(py_files, late):
            for error in errors:
                result.add_error(error)
            result.scanned.append(str(py_file.relative_to(plugin_dir)))

        return result

    # ── Propriétés pour compatibilité tests ───────────────────

    @property
    def forbidden(self) -> set[str]:
        return self._forbidden

    @property
    def allowed(self) -> set[str]:
        return self._allowed_exact | {f"{p}.*" for p in self._allowed_prefixes}

    # ── Fallback Python ──────────────────────────────────────

    def _scan_file_python(
        self,
        path: Path,
        result: ScanResult,
        local_modules: set[str],
    ) -> list[str]:
        """
        Scanne un fichier en un passage : les constats d'import vont tout de suite dans
        `result` ; les erreurs de builtins et d'attributs sont rendues à l'appelant, qui les
        ajoute après les imports de tous les fichiers (ordre historique des deux phases).

        Équivaut à `_scan_imports_python` suivi de `_check_builtins_and_attrs` sur le même
        fichier — comparé à ces deux fonctions dans `test_scan_single_pass.py`.
        """
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as e:
            result.add_error(f"{path}: erreur de syntaxe : {e}")
            return []
        except Exception as e:
            result.add_error(f"{path}: lecture impossible : {e}")
            return []

        late: list[str] = []
        forbidden = self._forbidden
        name_node, attribute_node = ast.Name, ast.Attribute
        import_node, import_from_node = ast.Import, ast.ImportFrom
        for node in _nodes(tree):
            kind = node.__class__
            if kind is name_node:
                if node.id in FORBIDDEN_BUILTINS:
                    late.append(
                        f"{path}:{node.lineno}: built-in interdit : {node.id!r}"
                    )
                elif node.id in forbidden:
                    late.append(f"{path}:{node.lineno}: accès interdit : {node.id!r}")
            elif kind is attribute_node:
                if node.attr in FORBIDDEN_ATTRIBUTES:
                    late.append(
                        f"{path}:{node.lineno}: attribut interdit : {node.attr!r}"
                    )
                elif node.attr in forbidden:
                    late.append(
                        f"{path}:{node.lineno}: accès interdit via attribut : "
                        f"{node.attr!r}"
                    )
            elif kind is import_node:
                for alias in node.names:
                    self._check_py(alias.name, node.lineno, path, result, local_modules)
            elif kind is import_from_node:
                # Seul node.module est le module source ; les alias sont des symboles.
                if node.level and node.level > 0:
                    continue  # import relatif → local
                if node.module:
                    self._check_py(
                        node.module, node.lineno, path, result, local_modules
                    )
        return late

    def _scan_imports_python(
        self,
        path: Path,
        result: ScanResult,
        local_modules: set[str],
    ) -> None:
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as e:
            result.add_error(f"{path}: erreur de syntaxe : {e}")
            return
        except Exception as e:
            result.add_error(f"{path}: lecture impossible : {e}")
            return

        for node in _nodes(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self._check_py(alias.name, node.lineno, path, result, local_modules)

            elif isinstance(node, ast.ImportFrom):
                # Seul node.module est le module source.
                # Les alias.name sont des symboles — on ne les vérifie PAS.
                if node.level and node.level > 0:
                    continue  # import relatif → local
                if node.module:
                    self._check_py(
                        node.module, node.lineno, path, result, local_modules
                    )

    def _check_py(
        self,
        module: str,
        lineno: int,
        path: Path,
        result: ScanResult,
        local_modules: set[str],
    ) -> None:
        root = module.split(".")[0]
        if root in local_modules or module in local_modules:
            return
        loc = f"{path}:{lineno}: "
        if root in self._forbidden:
            result.add_error(loc + f"import interdit — '{module}'")
        elif not self._is_allowed(module):
            result.add_warning(loc + f"import non whitelisté — '{module}'")

    def _is_allowed(self, module: str) -> bool:
        if module in self._allowed_exact:
            return True
        root = module.split(".")[0]
        if root in self._allowed_exact:
            return True
        for prefix in self._allowed_prefixes:
            if module == prefix:
                return True
            if module.startswith(prefix + "."):
                return True
        return False


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────


def _nodes(tree: ast.AST):
    """
    Les nœuds de `tree`, dans l'ordre de `ast.walk` (en largeur).

    `ast.walk` empile deux générateurs par nœud (`iter_child_nodes`, `iter_fields`) ; cette
    boucle lit les champs directement et parcourt un arbre en deux fois moins de temps. Le
    scan passe par ici pour chaque nœud de chaque fichier de chaque plugin, à chaque boot.
    """
    node_type = ast.AST
    todo: deque[ast.AST] = deque((tree,))
    pop, push = todo.popleft, todo.append
    while todo:
        node = pop()
        for field in node._fields:
            value = getattr(node, field, None)
            if isinstance(value, node_type):
                push(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, node_type):
                        push(item)
        yield node


def _collect_local_modules(src_dir: Path, files: list[Path] | None = None) -> set[str]:
    """
    Construit le set des modules locaux dans src/.

    Pour src/utils/helpers.py on enregistre "utils" ET "utils.helpers",
    couvrant `import utils`, `from utils import helpers`,
    `from utils.helpers import foo`.

    `files` : les `.py` de `src_dir`, quand l'appelant les a déjà listés.
    """
    local: set[str] = set()
    for py_file in src_dir.rglob("*.py") if files is None else files:
        rel = py_file.relative_to(src_dir).with_suffix("")
        parts = rel.parts
        for i in range(1, len(parts) + 1):
            local.add(".".join(parts[:i]))
    return local


def _check_builtins_and_attrs(
    path: Path,
    result: ScanResult,
    forbidden: set[str],
    *,
    report_unparsable: bool = False,
) -> None:
    """Vérifie les builtins dangereux et attributs interdits (nécessite l'AST).

    `report_unparsable` : signaler ici un fichier qui ne se parse pas. Il le faut quand la phase
    d'imports est passée par le scanner C++, qui ne rapporte PAS les erreurs de syntaxe — sinon un
    fichier illisible traversait tout le scan sans un mot et le plugin était déclaré conforme, alors
    qu'aucun de ses imports ni de ses builtins n'avait pu être examiné. Un scanner de sécurité doit
    échouer FERMÉ : ne pas savoir lire un fichier n'est pas la même chose que l'avoir trouvé sain.
    Avec le repli Python, `_scan_imports_python` l'a déjà dit : on ne le répète pas.
    """
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as e:
        if report_unparsable:
            result.add_error(f"{path}: erreur de syntaxe : {e}")
        return
    except Exception as e:
        if report_unparsable:
            result.add_error(f"{path}: lecture impossible : {e}")
        return

    for node in _nodes(tree):
        if isinstance(node, ast.Name):
            if node.id in FORBIDDEN_BUILTINS:
                result.add_error(
                    f"{path}:{node.lineno}: built-in interdit : {node.id!r}"
                )
            elif node.id in forbidden:
                result.add_error(f"{path}:{node.lineno}: accès interdit : {node.id!r}")

        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRIBUTES:
                result.add_error(
                    f"{path}:{node.lineno}: attribut interdit : {node.attr!r}"
                )
            elif node.attr in forbidden:
                result.add_error(
                    f"{path}:{node.lineno}: accès interdit via attribut : {node.attr!r}"
                )
