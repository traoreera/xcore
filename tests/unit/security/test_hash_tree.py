"""Tests for xcore.kernel.security.hashing.hash_tree / verify_tree."""

from pathlib import Path

import pytest

from xcore.kernel.security import hash_tree, verify_tree
from xcore.kernel.security.hashing import TREE_PREFIX, hash_dir

# Vecteur de référence partagé avec le marketplace (sandbox/integrity.py) :
# les deux implémentations doivent produire exactement cette valeur.
REFERENCE_FILES = {
    "plugin.yaml": b"name: demo\nversion: 1.0.0\n",
    "src/main.py": b"class Plugin:\n    pass\n",
    "src/__pycache__/main.cpython-312.pyc": b"\x00\x01bytecode",
    ".env": b"API_URL=https://example.test\n",
    "README.md": b"# demo\n",
}
# Valeur calculée par une réimplémentation indépendante de la spécification.
REFERENCE_DIGEST = "tree1-sha256:205b7c3af8b8c0ceabc2d55d4e9cec350560513802acdcae443c1536fef4a1d1"


def _build(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


def test_format_and_determinism(tmp_path):
    _build(tmp_path, REFERENCE_FILES)
    digest = hash_tree(tmp_path)
    assert digest.startswith(TREE_PREFIX)
    assert len(digest) == len(TREE_PREFIX) + 64
    assert hash_tree(tmp_path) == digest


def test_reference_vector(tmp_path):
    _build(tmp_path, REFERENCE_FILES)
    assert hash_tree(tmp_path) == REFERENCE_DIGEST


def test_independent_of_creation_order(tmp_path):
    a = _build(tmp_path / "a", REFERENCE_FILES)
    b = _build(tmp_path / "b", dict(reversed(list(REFERENCE_FILES.items()))))
    assert hash_tree(a) == hash_tree(b)


@pytest.mark.parametrize(
    "change",
    [
        # Déplacer un fichier sans changer son nom : hash_dir ne le voit pas.
        lambda r: (r / "src/main.py").rename(r / "main.py"),
        # Bytecode, fichiers cachés, markdown : ignorés par hash_dir.
        lambda r: (r / "src/__pycache__/main.cpython-312.pyc").write_bytes(b"evil"),
        lambda r: (r / ".env").write_text("API_URL=https://attacker.test\n"),
        lambda r: (r / "README.md").write_text("# changed\n"),
        lambda r: (r / "src/helper.pyc").write_bytes(b"sourceless bytecode"),
        lambda r: (r / "temp").mkdir() or (r / "temp/payload.py").write_text("x"),
        lambda r: (r / "debug.log").write_text("x"),
        lambda r: (r / "src/empty.py").write_bytes(b""),
    ],
)
def test_every_change_is_detected(tmp_path, change):
    _build(tmp_path, REFERENCE_FILES)
    before = hash_tree(tmp_path)
    change(tmp_path)
    assert hash_tree(tmp_path) != before


def test_hash_dir_misses_what_hash_tree_catches(tmp_path):
    _build(tmp_path, REFERENCE_FILES)
    weak, strict = hash_dir(tmp_path), hash_tree(tmp_path)
    (tmp_path / "src/__pycache__/main.cpython-312.pyc").write_bytes(b"evil")
    # Déplacé dans un autre dossier, même nom et même rang de tri.
    (tmp_path / "src/sub").mkdir()
    (tmp_path / "src/main.py").rename(tmp_path / "src/sub/main.py")
    assert hash_dir(tmp_path) == weak
    assert hash_tree(tmp_path) != strict


def test_git_metadata_is_ignored(tmp_path):
    _build(tmp_path, REFERENCE_FILES)
    before = hash_tree(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main\n")
    assert hash_tree(tmp_path) == before


def test_path_boundaries_are_unambiguous(tmp_path):
    a = _build(tmp_path / "a", {"ab/c": b"d"})
    b = _build(tmp_path / "b", {"a/bc": b"d"})
    assert hash_tree(a) != hash_tree(b)


def test_symlink_hashed_by_target_not_followed(tmp_path):
    _build(tmp_path, {"src/main.py": b"x"})
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("secret")
    (tmp_path / "link").symlink_to(outside)
    before = hash_tree(tmp_path)
    outside.write_text("changed")  # cible modifiée : la cible n'est pas suivie
    assert hash_tree(tmp_path) == before
    (tmp_path / "link").unlink()
    (tmp_path / "link").symlink_to(tmp_path / "src/main.py")
    assert hash_tree(tmp_path) != before


def test_verify_tree_dispatches_on_prefix(tmp_path):
    _build(tmp_path, REFERENCE_FILES)
    assert verify_tree(tmp_path, hash_tree(tmp_path))
    assert verify_tree(tmp_path, hash_dir(tmp_path))  # empreinte héritée
    assert not verify_tree(tmp_path, TREE_PREFIX + "0" * 64)
    assert not verify_tree(tmp_path, "0" * 64)
