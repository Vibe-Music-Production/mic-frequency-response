#!/usr/bin/env python3

import argparse
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Literal
from urllib.parse import urlsplit

from source_assets_lib.commands import _load_policy
from source_assets_lib.model import (
    ContractError,
    SourceAssetError,
    _load_meta_curve_files,
    load_manifest,
    validate_manifest,
)
from source_assets_lib.network import URLPolicy
from source_assets_lib.storage import AtomicArtifactStore


REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
INVENTORY_PATH = Path("config") / "source-inventory-v1.json"

# 值的開頭就是 URL 的欄位；後面若有註解文字，不屬於 URL。
_URL_FIELDS = frozenset(
    {
        "url",
        "asset",
        "spec_sheet",
        "alt_source",
        "also_published_at",
        "product_page",
        "landing_page",
    }
)
_NOTE_FIELD = "note"
_URL = re.compile(r"https://[^\s\"'()<>#]+")
_ANY_URL = re.compile(r"https?://")
_ENTRY_FIELDS = {
    "mic_slug",
    "source_field",
    "url",
    "kind",
    "role",
    "artifact_id",
    "media_type",
    "local_path",
    "allowed_hosts",
    "physical_page",
    "curve_files",
}
_REFERENCE_ROLES = {"product-page", "landing-page", "documentation-page"}
_MEDIA_TYPES = ("application/pdf", "image/svg+xml")


@dataclass(frozen=True)
class SourceObservation:
    mic_slug: str
    source_field: str
    url: str
    curve_files: tuple[str, ...]

    def key(self) -> tuple[str, str, str]:
        return (self.mic_slug, self.source_field, self.url)


@dataclass(frozen=True)
class InventoryEntry:
    mic_slug: str
    source_field: str
    url: str
    kind: Literal["artifact", "reference"]
    role: Literal["original", "product-page", "landing-page", "documentation-page"]
    artifact_id: str | None
    media_type: Literal["application/pdf", "image/svg+xml"] | None
    local_path: str | None
    allowed_hosts: tuple[str, ...]
    physical_page: int | None
    curve_files: tuple[str, ...]

    def key(self) -> tuple[str, str, str]:
        return (self.mic_slug, self.source_field, self.url)


def extract_source_observations(root: Path) -> list[SourceObservation]:
    observations = []
    for meta_path in _meta_paths(root):
        mic_dir = meta_path.parent
        curves = tuple(sorted(_load_meta_curve_files(mic_dir)))
        for field, value in _source_fields(meta_path):
            for url in _field_urls(meta_path, field, value):
                observations.append(
                    SourceObservation(mic_dir.name, f"source.{field}", url, curves)
                )
    return observations


def load_inventory(path: Path) -> list[InventoryEntry]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ContractError(f"無法讀取來源清單：{path}") from error
    if (
        not isinstance(document, dict)
        or set(document) != {"schema_version", "sources"}
        or type(document["schema_version"]) is not int
        or document["schema_version"] != 1
        or not isinstance(document["sources"], list)
    ):
        raise ContractError(f"來源清單頂層格式無效：{path}")
    return [
        _parse_entry(raw, index) for index, raw in enumerate(document["sources"])
    ]


def build_draft_documents(
    root: Path,
    inventory: Sequence[InventoryEntry],
) -> dict[str, dict]:
    """由固定清單產生 pending 草稿；純函式，不寫入 data tree。"""
    observed = {item.key(): item for item in extract_source_observations(root)}
    listed = {item.key(): item for item in inventory}
    if len(listed) != len(inventory):
        raise ContractError("來源清單含重複項目")
    if listed.keys() != observed.keys():
        difference = sorted(listed.keys() ^ observed.keys())
        raise ContractError(f"來源清單與 meta.yaml 不一致：{difference}")

    policy = _load_policy(root)
    documents: dict[str, dict] = {}
    for entry in inventory:
        document = documents.setdefault(
            entry.mic_slug,
            {
                "schema_version": 1,
                "mic_slug": entry.mic_slug,
                "references": [],
                "artifacts": [],
            },
        )
        if entry.kind == "reference":
            document["references"].append({"role": entry.role, "url": entry.url})
            continue
        document["artifacts"].append(
            {
                "id": entry.artifact_id,
                "role": entry.role,
                "availability": "pending",
                "source_url": entry.url,
                "local_path": entry.local_path,
                "media_type": entry.media_type,
                "curve_files": list(entry.curve_files),
                "redistribution": "local-only",
                "allowed_hosts": list(entry.allowed_hosts),
            }
        )
    for slug, document in documents.items():
        validate_manifest(document, root / "data" / slug, policy, allow_pending=True)
    return documents


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="build_source_manifests.py")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只核對清單，不寫檔")
    mode.add_argument("--write-drafts", action="store_true", help="寫入 pending 草稿")
    args = parser.parse_args(argv)
    try:
        inventory = load_inventory(REPOSITORY_ROOT / INVENTORY_PATH)
        documents = build_draft_documents(REPOSITORY_ROOT, inventory)
        if args.write_drafts:
            _write_drafts(REPOSITORY_ROOT, documents)
    except (SourceAssetError, OSError) as error:
        print(f"錯誤：{error}", file=sys.stderr)
        return error.exit_code if isinstance(error, SourceAssetError) else 1
    kinds = Counter(entry.kind for entry in inventory)
    pages_to_review = sum(
        entry.media_type == "application/pdf" and entry.physical_page is None
        for entry in inventory
    )
    print(
        f"microphones={len(documents)} sources={len(inventory)} "
        f"originals={kinds['artifact']} references={kinds['reference']} "
        f"pages_to_review={pages_to_review}"
    )
    return 0


def _write_drafts(root: Path, documents: dict[str, dict]) -> None:
    """先確認不會覆寫任何既有 manifest，再開始寫入。"""
    missing = []
    for slug, document in documents.items():
        target = root / "data" / slug / "source-manifest.json"
        if not target.exists() and not target.is_symlink():
            missing.append((target, document))
        elif load_manifest(target, allow_pending=True) != document:
            raise ContractError(f"既有 manifest 與草稿不同，拒絕覆寫：{target}")
    store = AtomicArtifactStore(root)
    for target, document in missing:
        store.publish_manifest(target, document)


def _meta_paths(root: Path) -> list[Path]:
    paths = sorted((root / "data").glob("*/meta.yaml"))
    if not paths:
        raise ContractError(f"找不到任何 meta.yaml：{root / 'data'}")
    return paths


def _source_fields(meta_path: Path) -> list[tuple[str, str]]:
    """只解析受控的頂層 `source:` mapping，不是通用 YAML parser。"""
    try:
        lines = meta_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise ContractError(f"無法讀取 meta.yaml：{meta_path}") from error
    fields: list[tuple[str, str]] = []
    in_source = False
    for line in lines:
        if not in_source:
            in_source = re.fullmatch(r"source:\s*(?:#.*)?", line) is not None
            continue
        if re.match(r"[^\s#]", line):
            break
        field = re.match(r" {2}([a-z_]+):\s*(.*)", line)
        if field is not None:
            fields.append((field.group(1), field.group(2)))
        elif fields:
            name, value = fields[-1]
            fields[-1] = (name, f"{value}\n{line.strip()}")
    if not fields:
        raise ContractError(f"meta.yaml 缺少 source mapping：{meta_path}")
    return fields


def _field_urls(meta_path: Path, field: str, value: str) -> list[str]:
    if field in _URL_FIELDS:
        match = _URL.match(value.lstrip("\"'"))
        if match is None:
            raise ContractError(f"source.{field} 開頭必須是 HTTPS URL：{meta_path}")
        urls = [match.group()]
    elif field == _NOTE_FIELD:
        urls = [match.rstrip(".,;") for match in _URL.findall(value)]
    else:
        urls = []
    if len(_ANY_URL.findall(value)) != len(urls):
        raise ContractError(f"source.{field} 含有未受控的 URL：{meta_path}")
    return urls


def _parse_entry(raw: object, index: int) -> InventoryEntry:
    label = f"sources[{index}]"
    if not isinstance(raw, dict) or set(raw) != _ENTRY_FIELDS:
        raise ContractError(f"{label} 欄位無效")
    for field in ("mic_slug", "source_field", "url", "kind", "role"):
        if not isinstance(raw[field], str) or not raw[field]:
            raise ContractError(f"{label}.{field} 必須是非空字串")
    for field in ("allowed_hosts", "curve_files"):
        if not isinstance(raw[field], list) or any(
            not isinstance(item, str) or not item for item in raw[field]
        ):
            raise ContractError(f"{label}.{field} 必須是字串 array")
    try:
        hostname = urlsplit(raw["url"]).hostname or ""
    except ValueError as error:
        raise ContractError(f"{label}.url 無效") from error
    URLPolicy.parse(raw["url"], frozenset({hostname}))

    page = raw["physical_page"]
    if raw["kind"] == "artifact":
        valid = (
            raw["role"] == "original"
            and raw["media_type"] in _MEDIA_TYPES
            and all(
                isinstance(raw[field], str) and raw[field]
                for field in ("artifact_id", "local_path")
            )
            and raw["allowed_hosts"]
            and raw["curve_files"]
            and (
                page is None
                or (
                    type(page) is int
                    and page >= 1
                    and raw["media_type"] == "application/pdf"
                )
            )
        )
    elif raw["kind"] == "reference":
        valid = (
            raw["role"] in _REFERENCE_ROLES
            and all(
                raw[field] is None
                for field in (
                    "artifact_id",
                    "media_type",
                    "local_path",
                    "physical_page",
                )
            )
            and not raw["allowed_hosts"]
            and not raw["curve_files"]
        )
    else:
        valid = False
    if not valid:
        raise ContractError(f"{label} 的 kind、role 與欄位組合無效")
    return InventoryEntry(
        **{
            **raw,
            "allowed_hosts": tuple(raw["allowed_hosts"]),
            "curve_files": tuple(raw["curve_files"]),
        }
    )


if __name__ == "__main__":
    raise SystemExit(main())
