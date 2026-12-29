"""Install Deep Diagnose into OpsHarness, with an opt-in backed-up upgrade."""
import argparse
import errno
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory, mkdtemp


SOURCE = Path(__file__).resolve().parent
FILES = (
    "SKILL.md",
    "references/state.md",
    "references/probes.md",
    "references/evidence-policy.md",
    "references/opsharness-memory.md",
    "references/runtime-integration.md",
    "scripts/memory.py",
    "scripts/provenance.py",
    "scripts/state.py",
    "scripts/test_state.py",
)


def matches(target: Path) -> bool:
    for name in FILES:
        path = target / name
        if (path.parent.is_symlink() or path.is_symlink() or not path.is_file()
                or path.read_bytes() != (SOURCE / name).read_bytes()):
            return False
    return True


def backup_existing(target: Path, parent: Path) -> Path:
    # Reject unexpected files such as a case directory or an unrelated installation.
    allowed = set(FILES) | {"scripts", "references", "scripts/__pycache__",
                            "README.md", "install.py", ".gitignore"}
    for path in target.rglob("*"):
        relative = path.relative_to(target)
        cache = relative.parent.as_posix() == "scripts/__pycache__" and path.suffix == ".pyc"
        if path.is_symlink() or (relative.as_posix() not in allowed and not cache):
            raise ValueError(f"В папке навыка есть дополнительные файлы или ссылки: {relative}. "
                             "Сохраните их отдельно перед обновлением.")
    if "name: deep-diagnose" not in (target / "SKILL.md").read_text(encoding="utf-8").splitlines():
        raise ValueError("Не удалось определить установленный навык. Файлы не изменены.")
    parent = parent.expanduser().resolve()
    if target.parent in (parent, *parent.parents):
        raise ValueError("Выберите место для копии вне каталога skills.")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(mkdtemp(prefix="backup-", dir=parent)) / target.name
    try:
        target.rename(backup)
    except OSError as err:
        backup.parent.rmdir()
        if err.errno == errno.EXDEV:
            raise ValueError("Укажите --backup-dir на том же диске, что и OpsHarness.") from err
        raise
    return backup


def install(root: Path, *, upgrade=False, backup_dir=None) -> Path:
    skills = root.expanduser().resolve(strict=True) / "skills"
    if skills.is_symlink() or not (skills / "diagnose" / "SKILL.md").is_file():
        raise ValueError("Укажите корень OpsHarness с файлом skills/diagnose/SKILL.md.")
    target = skills / "deep-diagnose"
    if target.is_symlink():
        raise ValueError(f"Символическая ссылка оставлена без изменений: {target}")
    existing = target.exists()
    if existing:
        if matches(target):
            return target
        if not upgrade:
            raise ValueError(f"В {target} уже есть другая версия. Для обновления с копией "
                             "добавьте --upgrade. Файлы не изменены.")

    # Build the whole package before moving any installed files.
    with TemporaryDirectory(dir=skills) as tmp:
        staged = Path(tmp) / target.name
        for name in FILES:
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(SOURCE / name, path)
        backup = None
        if existing:
            parent = backup_dir or Path.home() / ".local/state/deep-diagnose/backups"
            backup = backup_existing(target, parent)
        try:
            staged.rename(target)
        except OSError:
            if backup:
                try:
                    backup.rename(target)
                except OSError as rollback:
                    raise ValueError(f"Сбой установки. Предыдущая версия в {backup}") from rollback
            raise
        if backup:
            print(f"Предыдущая версия сохранена: {backup}")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("opsharness", type=Path, help="Путь к рабочему каталогу OpsHarness")
    parser.add_argument("--upgrade", action="store_true", help="Сохранить старую версию и установить v2")
    parser.add_argument("--backup-dir", type=Path, help="Каталог для резервных копий вне skills")
    args = parser.parse_args()
    try:
        target = install(args.opsharness, upgrade=args.upgrade, backup_dir=args.backup_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Deep Diagnose v2 готов. Путь для GigaCode: {target / 'SKILL.md'}")


if __name__ == "__main__":
    main()
