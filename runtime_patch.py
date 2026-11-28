"""Apply narrowly-scoped runtime adjustments to the ZIP-distributed collector."""
from __future__ import annotations

import argparse
from pathlib import Path

OLD = 'ep.market_watch(cfg), endpoint="market_watch", cache="ttl")'
NEW = 'ep.market_watch(cfg), endpoint="market_watch", cache="none")'


def apply(root: Path) -> bool:
    target = root / "services" / "equities.py"
    if not target.is_file():
        raise FileNotFoundError(f"collector source not found: {target}")
    source = target.read_text(encoding="utf-8")
    if NEW in source:
        return False
    if source.count(OLD) != 1:
        raise RuntimeError("market-watch cache call changed; refusing an unsafe automatic patch")
    target.write_text(source.replace(OLD, NEW, 1), encoding="utf-8")
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("app_dir", type=Path)
    args = parser.parse_args(argv)
    changed = apply(args.app_dir)
    print("market-watch cache: " + ("disabled (patched)" if changed else "already patched"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
