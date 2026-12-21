"""0004 受信基准。只接受镜像中复核过的源文件和独立冻结的逐步目录。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.notify.release import MANIFEST_SHA, NEW, load_manifest

ROOT = Path(__file__).resolve().parent
BASELINE = ROOT.parents[1] / "app/notify/foundation.json"
IDENTIFIER = re.compile("[a-z][a-z0-9_]{0,62}")
BOUNDARY = "-- D132 · 0004_qingluan_v2_foundation\n"


@dataclass(frozen=True)
class Step:
    number: int
    name: str
    ddl: str
    catalog: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.ddl.encode()).hexdigest()

    @property
    def receipt(self) -> str:
        return (
            "INSERT INTO public.notify_migration_substeps"
            "(migration_rev,step_no,step_name,ddl_sha256)\n"
            f"VALUES ('{NEW}',{self.number},'{self.name}','{self.digest}');"
        )


@dataclass(frozen=True)
class Link:
    table: str
    name: str
    column: str
    parent: str

    @property
    def values(self) -> str:
        return f"('{self.table}','{self.name}','{self.column}','{self.parent}')"

    def statement(self, validate: bool) -> str:
        base = f"ALTER TABLE public.{self.table}"
        if validate:
            return f"{base} VALIDATE CONSTRAINT {self.name}"
        return (
            f"{base} ADD CONSTRAINT {self.name} FOREIGN KEY({self.column})"
            f" REFERENCES public.{self.parent}(id) ON DELETE RESTRICT NOT VALID"
        )


@dataclass(frozen=True)
class Plan:
    steps: tuple[Step, ...]
    links: tuple[Link, ...]

    def schema(self) -> str:
        """仅供空库的规范定义，永远不拿这段文本直接升级存量库。"""
        return (
            BOUNDARY
            + "\n".join(f"{s.ddl.rstrip().removesuffix(';')};\n{s.receipt}" for s in self.steps)
            + "\n"
        )


def verified() -> Plan:
    """从独立核验样本装载，不允许外部路径、环境变量或目标库覆盖。"""
    raw = BASELINE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != MANIFEST_SHA:
        raise RuntimeError("untrusted foundation manifest")
    manifest = load_manifest()
    catalogs = json.loads(raw)["catalog_by_step"]
    if (
        len(catalogs) != 51
        or len(set(catalogs)) != 51
        or catalogs[-1] != manifest.catalog
        or any(not re.fullmatch("[0-9a-f]{64}", s) for s in catalogs)
    ):
        raise RuntimeError("invalid catalog baseline")
    source = "\n".join(f.read_text(encoding="utf-8") for f in sorted(ROOT.glob("0?_*.sql")))
    steps = [Step(1, "foundation", source, catalogs[0])]
    links: list[Link] = []
    for index, row in enumerate(json.loads((ROOT / "fk_plan.json").read_bytes()), 2):
        link = Link(row["table"], row["name"], row["column"], row["parent"])
        validate = index > 26
        if any(
            not IDENTIFIER.fullmatch(item)
            for item in (link.table, link.name, link.column, link.parent)
        ) or (
            row["validate"] is not validate
            or row["step"] != index
            or link.statement(validate) != row["sql"]
        ):
            raise RuntimeError("unexpected foreign key definition")
        if validate:
            if index > 51 or links[index - 27] != link:
                raise RuntimeError("foreign key changed during validation")
        else:
            links.append(link)
        steps.append(
            Step(
                index,
                link.name + ("_validate" if validate else "_add"),
                row["sql"],
                catalogs[index - 1],
            )
        )
    if (
        len(set(links)) != 25
        or tuple((s.number, s.name, s.digest) for s in steps) != manifest.steps
        or "$d132_ddl$" in source
        or "$d132_control$" in source
    ):
        raise RuntimeError("D132 source differs from approved steps")
    return Plan(tuple(steps), tuple(links))
