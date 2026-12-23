from collections.abc import Callable, Sequence
import copy
from dataclasses import dataclass, replace
import hashlib
import io
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

from .commands import (
    CommandContext,
    OperationSummary,
    Selector,
    _classify_local_error,
    _ensure_source_directory,
    _load_policy,
    _manifest_paths,
    _utc_timestamp,
    _validate_bootstrap_manifest,
    _validated_mic_directory,
    _verify_file,
)
from .model import (
    ContractError,
    IntegrityError,
    Policy,
    SourceAssetError,
    load_manifest,
    validate_manifest,
)
from .storage import (
    DirectoryIdentity,
    FileDigest,
    capture_local_directory_identity,
    inspect_local_file,
    link_local_file_if_absent,
    local_file_exists,
    remove_local_file,
    resolve_local_path,
)


CropBox = tuple[int, int, int, int]

RENDER_DPI = 300
RENDER_TOOL = "pdftocairo"
CROP_TOOL = "Pillow"
_RENDER_TIMEOUT_SECONDS = 120
_OUTPUT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.png")
_POPPLER_VERSION = re.compile(r"pdftocairo version ([0-9]+(?:\.[0-9]+)+)")


@dataclass(frozen=True)
class _Workspace:
    root: Path
    mic_dir: Path
    manifest_path: Path
    mic_identity: DirectoryIdentity
    source_identity: DirectoryIdentity
    policy: Policy
    document: dict


def render_page(
    root: Path,
    mic: str,
    artifact_id: str,
    parent_id: str,
    output: str,
    page: int,
    dpi: int,
    accept_new: bool,
    context: CommandContext,
) -> OperationSummary:
    def operation() -> None:
        _require_accept_new(accept_new)
        if type(dpi) is not int or dpi != RENDER_DPI:
            raise ContractError(f"render dpi 必須是 {RENDER_DPI}")
        if type(page) is not int or page < 1:
            raise ContractError("page 必須是從 1 開始的整數")
        _generate(
            root,
            mic,
            {
                "id": artifact_id,
                "role": "rendered-page",
                "local_path": _output_path(output),
                "derived_from": parent_id,
            },
            {"page": page, "render_dpi": RENDER_DPI},
            context,
        )

    return _summarize_single(operation)


def crop_chart(
    root: Path,
    mic: str,
    artifact_id: str,
    parent_id: str,
    output: str,
    crop_box: CropBox,
    curves: Sequence[str],
    accept_new: bool,
    context: CommandContext,
) -> OperationSummary:
    def operation() -> None:
        _require_accept_new(accept_new)
        if len(crop_box) != 4 or any(type(item) is not int for item in crop_box):
            raise ContractError("crop box 必須是四個整數")
        _generate(
            root,
            mic,
            {
                "id": artifact_id,
                "role": "chart-crop",
                "local_path": _output_path(output),
                "derived_from": parent_id,
                "curve_files": list(curves),
            },
            {"crop_box_px": list(crop_box)},
            context,
        )

    return _summarize_single(operation)


def derive(root: Path, selector: Selector, context: CommandContext) -> OperationSummary:
    try:
        manifest_paths = _manifest_paths(root, selector)
    except (SourceAssetError, OSError) as error:
        return OperationSummary(0, 0, 1, _report_failure(error))
    if not manifest_paths:
        return OperationSummary(0, 0, 1, 1)
    available = 0
    failed = 0
    exit_code = 0
    for manifest_path in manifest_paths:
        try:
            workspace = _open_workspace(root, manifest_path, strict=True)
        except (SourceAssetError, OSError) as error:
            failed += 1
            exit_code = max(exit_code, _report_failure(error))
            continue
        for artifact in _derived_in_order(workspace.document):
            try:
                _replay(workspace, artifact, context)
            except (SourceAssetError, OSError) as error:
                failed += 1
                exit_code = max(exit_code, _report_failure(error))
            else:
                available += 1
    return OperationSummary(available, 0, failed, exit_code)


def repair_stale(
    root: Path,
    mic: str,
    parent_id: str,
    accept_new: bool,
    context: CommandContext,
) -> OperationSummary:
    try:
        _require_accept_new(accept_new)
        generated_at = _utc_timestamp(context.now())
        workspace = _open_workspace(root, _manifest_path(root, mic), strict=False)
        parent = _require_fresh_artifact(workspace.document, parent_id)
        _read_verified(workspace, parent)
    except (SourceAssetError, OSError) as error:
        return OperationSummary(0, 0, 1, _report_failure(error))

    available = 0
    failed_ids: set[str] = set()
    exit_code = 0
    selected = {parent_id}
    for snapshot in _derived_in_order(workspace.document):
        if snapshot["derived_from"] not in selected:
            continue
        selected.add(snapshot["id"])
        try:
            if snapshot["derived_from"] in failed_ids:
                raise IntegrityError(f"parent 重建失敗，略過 descendant：{snapshot['id']}")
            document = _rebuild_if_stale(workspace, snapshot, generated_at, context)
        except (SourceAssetError, OSError) as error:
            failed_ids.add(snapshot["id"])
            exit_code = max(exit_code, _report_failure(error))
            try:
                # manifest 可能在寫入後才回報失敗；重讀磁碟上的版本，避免下一次發布蓋掉它。
                document = load_manifest(workspace.manifest_path, allow_pending=True)
            except (SourceAssetError, OSError) as reload_error:
                exit_code = max(exit_code, _report_failure(reload_error))
                break
            workspace = replace(workspace, document=document)
        else:
            workspace = replace(workspace, document=document)
            available += 1
    return OperationSummary(available, 0, len(failed_ids), exit_code)


def _derived_in_order(document: dict) -> list[dict]:
    """依 original → rendered-page → chart-crop 的固定推導層次排列。"""
    return [
        artifact
        for role in ("rendered-page", "chart-crop")
        for artifact in document["artifacts"]
        if artifact["role"] == role
    ]


def _replay(workspace: _Workspace, artifact: dict, context: CommandContext) -> None:
    target = resolve_local_path(workspace.mic_dir, artifact["local_path"])
    if local_file_exists(
        target,
        workspace.root,
        expected_parent_identity=workspace.source_identity,
    ):
        _verify_file(target, artifact, workspace.root, workspace.source_identity)
        return
    parent = _find_artifact(workspace.document, artifact["derived_from"])
    content, derivation = _produce(
        workspace,
        parent,
        artifact["role"],
        artifact["derivation"],
    )
    if derivation != artifact["derivation"]:
        raise ContractError(f"本機工具或版本與 manifest 不同：{artifact['id']}")
    if _digest(content) != FileDigest(artifact["size_bytes"], artifact["sha256"]):
        raise IntegrityError(f"重播結果與 manifest 不符：{artifact['id']}")
    _install(workspace, target, content, None, context)


def _rebuild_if_stale(
    workspace: _Workspace,
    artifact: dict,
    generated_at: str,
    context: CommandContext,
) -> dict:
    parent = _find_artifact(workspace.document, artifact["derived_from"])
    target = resolve_local_path(workspace.mic_dir, artifact["local_path"])
    if not local_file_exists(
        target,
        workspace.root,
        expected_parent_identity=workspace.source_identity,
    ):
        raise IntegrityError(f"衍生圖缺少本機檔案：{target}")
    if artifact["derived_from_sha256"] == parent["sha256"]:
        _verify_file(target, artifact, workspace.root, workspace.source_identity)
        return workspace.document
    content, derivation = _produce(
        workspace,
        parent,
        artifact["role"],
        artifact["derivation"],
    )
    identity = {
        field: artifact[field]
        for field in ("id", "role", "local_path", "derived_from", "curve_files")
        if field in artifact
    }
    return _record(
        workspace,
        identity,
        parent,
        derivation,
        content,
        generated_at,
        context,
    )


def _report_failure(error: SourceAssetError | OSError) -> int:
    """把失敗原因寫到 stderr；衍生命令不碰網路，訊息只含本機路徑。"""
    classified = _classify_local_error(error)
    print(f"錯誤：{classified}", file=sys.stderr)
    return classified.exit_code


def _summarize_single(operation: Callable[[], None]) -> OperationSummary:
    try:
        operation()
    except (SourceAssetError, OSError) as error:
        return OperationSummary(0, 0, 1, _report_failure(error))
    return OperationSummary(1, 0, 0, 0)


def _require_accept_new(accept_new: bool) -> None:
    if accept_new is not True:
        raise ContractError("建立或更新衍生圖的信任必須明確指定 --accept-new")


def _output_path(output: str) -> str:
    if not isinstance(output, str) or _OUTPUT_NAME.fullmatch(output) is None:
        raise ContractError(f"輸出必須是單一 .png 檔名：{output}")
    return f"source/{output}"


def _manifest_path(root: Path, mic: str) -> Path:
    return _manifest_paths(root, Selector.mic(mic))[0]


def _open_workspace(root: Path, manifest_path: Path, *, strict: bool) -> _Workspace:
    """載入單一麥克風的 manifest；strict 時拒絕 pending 與 stale。"""
    policy = _load_policy(root)
    mic_dir = _validated_mic_directory(root, manifest_path)
    mic_identity = capture_local_directory_identity(mic_dir, root)
    # 其他原檔可能還在 bootstrap，因此人工產生衍生圖時允許未提交的 pending draft。
    document = load_manifest(manifest_path, allow_pending=not strict)
    if strict:
        validate_manifest(document, mic_dir, policy, allow_pending=False)
    else:
        _validate_except_staleness(document, mic_dir, policy)
    source_identity = capture_local_directory_identity(
        _ensure_source_directory(mic_dir, root),
        root,
    )
    if capture_local_directory_identity(mic_dir, root) != mic_identity:
        raise ContractError(f"麥克風資料夾在 manifest 載入期間遭替換：{mic_dir}")
    return _Workspace(
        root,
        mic_dir,
        manifest_path,
        mic_identity,
        source_identity,
        policy,
        document,
    )


def _validate_except_staleness(document: dict, mic_dir: Path, policy: Policy) -> None:
    """套用完整契約，但容許推導鏈的 parent hash 過期。

    重新產生 parent 後，descendant 在被重建之前必然是 stale；此時仍要能寫入
    manifest。verify 與 derive 使用未放寬的 validate_manifest，會照常拒絕。
    """
    staged = copy.deepcopy(document)
    by_id = {artifact["id"]: artifact for artifact in staged["artifacts"]}
    for artifact in staged["artifacts"]:
        parent = by_id.get(artifact.get("derived_from"))
        if parent is not None and "sha256" in parent:
            artifact["derived_from_sha256"] = parent["sha256"]
    _validate_bootstrap_manifest(staged, mic_dir, policy)


def _find_artifact(document: dict, artifact_id: str) -> dict | None:
    return next(
        (item for item in document["artifacts"] if item["id"] == artifact_id),
        None,
    )


def _require_fresh_parent(document: dict, parent_id: str, role: str) -> dict:
    parent = _require_available(document, parent_id)
    if role == "rendered-page":
        valid = (
            parent["role"] == "original" and parent["media_type"] == "application/pdf"
        )
    else:
        valid = parent["role"] == "rendered-page"
    if not valid:
        raise ContractError(f"{role} 不可由此 parent 產生：{parent_id}")
    return _require_fresh_artifact(document, parent_id)


def _require_available(document: dict, artifact_id: str) -> dict:
    artifact = _find_artifact(document, artifact_id)
    if artifact is None or artifact["availability"] != "available":
        raise ContractError(f"parent 必須是 available artifact：{artifact_id}")
    return artifact


def _require_fresh_artifact(document: dict, artifact_id: str) -> dict:
    artifact = _require_available(document, artifact_id)
    ancestor = artifact
    while "derived_from" in ancestor:
        grandparent = _find_artifact(document, ancestor["derived_from"])
        if ancestor["derived_from_sha256"] != grandparent["sha256"]:
            raise IntegrityError(f"parent 已過期，必須先重建：{ancestor['id']}")
        ancestor = grandparent
    return artifact


def _generate(
    root: Path,
    mic: str,
    identity: dict,
    recipe: dict,
    context: CommandContext,
) -> None:
    generated_at = _utc_timestamp(context.now())
    workspace = _open_workspace(root, _manifest_path(root, mic), strict=False)
    existing = _find_artifact(workspace.document, identity["id"])
    if existing is not None and any(
        existing.get(field) != identity[field]
        for field in ("role", "local_path", "derived_from")
    ):
        raise ContractError(f"既有 artifact 的角色、路徑或 parent 不得變更：{identity['id']}")
    parent = _require_fresh_parent(
        workspace.document,
        identity["derived_from"],
        identity["role"],
    )
    content, derivation = _produce(workspace, parent, identity["role"], recipe)
    _record(workspace, identity, parent, derivation, content, generated_at, context)


def _record(
    workspace: _Workspace,
    identity: dict,
    parent: dict,
    derivation: dict,
    content: bytes,
    generated_at: str,
    context: CommandContext,
) -> dict:
    """驗證更新後的 manifest、安裝圖檔，最後才發布 manifest。"""
    digest = _digest(content)
    previous = _find_artifact(workspace.document, identity["id"])
    artifact = {
        **identity,
        "availability": "available",
        "derived_from_sha256": parent["sha256"],
        "derivation": derivation,
        "media_type": "image/png",
        "size_bytes": digest.size_bytes,
        "sha256": digest.sha256,
        "generated_at": generated_at,
        "redistribution": "local-only",
    }
    updated = copy.deepcopy(workspace.document)
    if previous is None:
        updated["artifacts"].append(artifact)
    else:
        updated["artifacts"] = [
            artifact if item["id"] == artifact["id"] else item
            for item in updated["artifacts"]
        ]
    _validate_except_staleness(updated, workspace.mic_dir, workspace.policy)
    _install(
        workspace,
        resolve_local_path(workspace.mic_dir, artifact["local_path"]),
        content,
        None
        if previous is None
        else FileDigest(previous["size_bytes"], previous["sha256"]),
        context,
    )
    context.store.publish_manifest(
        workspace.manifest_path,
        updated,
        expected_parent_identity=workspace.mic_identity,
    )
    return updated


def _install(
    workspace: _Workspace,
    target: Path,
    content: bytes,
    recorded: FileDigest | None,
    context: CommandContext,
) -> None:
    """安裝衍生圖，但只取代 manifest 已登錄過的內容。

    目的檔若和這次重新產生的內容完全相同，代表上次在發布圖檔後、更新 manifest 前
    中斷，可直接採用；其他未登錄的內容一律拒絕，不覆寫也不刪除。
    """
    digest = _digest(content)
    producer = lambda handle: handle.write(content)
    if local_file_exists(
        target,
        workspace.root,
        expected_parent_identity=workspace.source_identity,
    ):
        current = inspect_local_file(
            target,
            "image/png",
            workspace.root,
            expected_parent_identity=workspace.source_identity,
        )
        if current == digest:
            return
        if current != recorded:
            raise IntegrityError(f"既有檔案不是已登錄的衍生圖，拒絕覆寫：{target}")
        context.store.publish_blob(
            target,
            "image/png",
            producer,
            expected_parent_identity=workspace.source_identity,
        )
        return

    candidate = target.parent / (
        f".{target.name}.derive-{secrets.token_hex(16)}.candidate"
    )
    primary_error = None
    try:
        context.store.publish_blob(
            candidate,
            "image/png",
            producer,
            expected_parent_identity=workspace.source_identity,
        )
        link_local_file_if_absent(
            candidate,
            target,
            workspace.root,
            expected_parent_identity=workspace.source_identity,
        )
        installed = inspect_local_file(
            target,
            "image/png",
            workspace.root,
            expected_parent_identity=workspace.source_identity,
        )
        if installed != digest:
            raise IntegrityError(f"發布後衍生圖內容不符：{target}")
    except BaseException as error:
        primary_error = error
        raise
    finally:
        try:
            remove_local_file(
                candidate,
                workspace.root,
                expected_parent_identity=workspace.source_identity,
            )
        except SourceAssetError as cleanup_error:
            if primary_error is None:
                raise
            primary_error.add_note(f"衍生圖候選檔清理失敗：{cleanup_error}")


def _produce(
    workspace: _Workspace,
    parent: dict,
    role: str,
    recipe: dict,
) -> tuple[bytes, dict]:
    parent_content = _read_verified(workspace, parent)
    if role == "rendered-page":
        content = _run_pdftocairo(parent_content, recipe["page"])
        return content, {
            "page": recipe["page"],
            "render_dpi": RENDER_DPI,
            "render_tool": RENDER_TOOL,
            "render_tool_version": _poppler_version(),
        }
    content, pillow_version = _crop_png(parent_content, recipe["crop_box_px"])
    return content, {
        "crop_box_px": list(recipe["crop_box_px"]),
        "crop_tool": CROP_TOOL,
        "crop_tool_version": pillow_version,
    }


def _read_verified(workspace: _Workspace, artifact: dict) -> bytes:
    """讀取 artifact，並保證實際交給工具的位元組就是 manifest 登錄的內容。"""
    path = resolve_local_path(workspace.mic_dir, artifact["local_path"])
    if not local_file_exists(
        path,
        workspace.root,
        expected_parent_identity=workspace.source_identity,
    ):
        raise IntegrityError(f"available artifact 缺少本機檔案：{path}")
    _verify_file(path, artifact, workspace.root, workspace.source_identity)
    content = path.read_bytes()
    if _digest(content) != FileDigest(artifact["size_bytes"], artifact["sha256"]):
        raise IntegrityError(f"本機 artifact 與 manifest 不符：{path}")
    return content


def _digest(content: bytes) -> FileDigest:
    return FileDigest(len(content), hashlib.sha256(content).hexdigest())


def _run_poppler(arguments: Sequence[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [RENDER_TOOL, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_RENDER_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as error:
        raise ContractError(f"無法執行 {RENDER_TOOL}，請先安裝 Poppler") from error
    except subprocess.TimeoutExpired as error:
        raise IntegrityError(f"{RENDER_TOOL} 執行逾時") from error


def _poppler_version() -> str:
    result = _run_poppler(["-v"])
    match = _POPPLER_VERSION.search(
        (result.stderr + result.stdout).decode("utf-8", "replace")
    )
    if result.returncode != 0 or match is None:
        raise ContractError(f"無法取得 {RENDER_TOOL} 版本")
    return match.group(1)


def _run_pdftocairo(content: bytes, page: int) -> bytes:
    with tempfile.TemporaryDirectory(prefix="source-assets-") as directory:
        source = Path(directory) / "input.pdf"
        prefix = Path(directory) / "output"
        source.write_bytes(content)
        result = _run_poppler(
            [
                "-png",
                "-r",
                str(RENDER_DPI),
                "-f",
                str(page),
                "-l",
                str(page),
                "-singlefile",
                str(source),
                str(prefix),
            ]
        )
        rendered = prefix.with_suffix(".png")
        if result.returncode != 0 or not rendered.is_file():
            raise IntegrityError(f"{RENDER_TOOL} 無法產生第 {page} 頁")
        return rendered.read_bytes()


def _crop_png(content: bytes, crop_box: Sequence[int]) -> tuple[bytes, str]:
    # 只有裁圖需要 Pillow；fetch、verify 與 bootstrap 維持只用標準函式庫。
    try:
        import PIL
        from PIL import Image
    except ImportError as error:
        raise ContractError(
            "裁圖需要 Pillow，請先安裝 requirements-source-assets.txt"
        ) from error
    left, top, right, bottom = crop_box
    handle = io.BytesIO()
    try:
        with Image.open(io.BytesIO(content), formats=("PNG",)) as image:
            width, height = image.size
            if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                raise ContractError(
                    f"crop box 必須非空且位於 {width}x{height} 圖片內：{list(crop_box)}"
                )
            image.crop((left, top, right, bottom)).save(handle, "PNG")
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise IntegrityError("rendered page 不是可裁切的 PNG") from error
    return handle.getvalue(), PIL.__version__
