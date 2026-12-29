"""Copy the bundled Deep Diagnose skill into a working OpsHarness checkout."""
import argparse
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory


SOURCE = Path(__file__).resolve().parent
FILES = (
    "SKILL.md",
    "references/state.md",
    "references/probes.md",
    "scripts/state.py",
    "scripts/test_state.py",
)


def install(root: Path) -> Path:
    skills = root.expanduser().resolve(strict=True) / "skills"
    if skills.is_symlink() or not (skills / "diagnose" / "SKILL.md").is_file():
        raise ValueError("Укажите корень OpsHarness с файлом skills/diagnose/SKILL.md.")
    target = skills / "deep-diagnose"
    if target.is_symlink():
        raise ValueError(f"Символическая ссылка оставлена без изменений: {target}")
    if target.exists():
        for name in FILES:
            path = target / name
            if (path.parent.is_symlink() or path.is_symlink() or not path.is_file()
                    or path.read_bytes() != (SOURCE / name).read_bytes()):
                raise ValueError(
                    f"В {target} уже есть другая версия. Сохраните её отдельно "
                    "и освободите путь перед установкой. Файлы не изменены."
                )
        return target

    # Publish only a complete skill. Never copy logs or case files from the workspace.
    with TemporaryDirectory(dir=skills) as tmp:
        staged = Path(tmp) / target.name
        for name in FILES:
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(SOURCE / name, path)
        staged.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("opsharness", type=Path, help="Путь к рабочему каталогу OpsHarness")
    try:
        target = install(parser.parse_args().opsharness)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Deep Diagnose готов. Путь для GigaCode: {target / 'SKILL.md'}")


if __name__ == "__main__":
    main()
