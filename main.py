import asyncio
import base64
import hashlib
import httpx
import io
import functools
import json
import os
import random
import re
import requests
import shutil
import sqlite3
import struct
import sys
import time
import zlib
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

import UnityPy
import xml.etree.ElementTree as ET
from PIL import Image, ImageFile
from typing_extensions import ParamSpec, override

# 依赖的辅助模块在仓库根目录，不依赖 Windows 的 D:\Data 路径
from _download_github_directory import DownloadTask
from unity_json_adapt import adapt_official_json, output_filename_for
from _swf_handle import (
	AMF3Reader,
	extract_binary_data,
	extract_swf_data,
)
from _pet_anim_export import export_all_pet_animations

from pytz import timezone

ImageFile.LOAD_TRUNCATED_IMAGES = True

# CI/Docker 里 stdout 默认全缓冲，不 -u 时要等进程结束才看得到 print
try:
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
    sys.stderr.reconfigure(line_buffering=True)  # type: ignore[attr-defined]
except Exception:
    pass


def _log(msg: str) -> None:
    print(msg, flush=True)

# === 路径配置（让脚本在 GitHub Actions/Linux 下也能跑）===
REPO_ROOT = Path(__file__).resolve().parent
OUTPUT_ROOT = Path(os.getenv("OUTPUT_ROOT", REPO_ROOT / "generated_files")).resolve()
PLUGIN_BASE_DIR = Path(os.getenv("PLUGIN_BASE_DIR", OUTPUT_ROOT / "plugins")).resolve()
data_path = Path(os.getenv("DATA_PATH", PLUGIN_BASE_DIR / "新数据")).resolve()
DB_DIR = Path(os.getenv("DB_DIR", OUTPUT_ROOT / "db")).resolve()
FLASH_DIR = Path(os.getenv("FLASH_DIR", OUTPUT_ROOT / "flash")).resolve()
FFDEC_JAR_PATH = Path(os.getenv("FFDEC_JAR_PATH", PLUGIN_BASE_DIR / "ffdec_26.2.1" / "ffdec.jar")).resolve()

LOCAL_BASE = str(PLUGIN_BASE_DIR)
IMG_LOCAL_BASE = LOCAL_BASE

OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
PLUGIN_BASE_DIR.mkdir(parents=True, exist_ok=True)
data_path.mkdir(parents=True, exist_ok=True)
DB_DIR.mkdir(parents=True, exist_ok=True)
FLASH_DIR.mkdir(parents=True, exist_ok=True)

# 确保能导入仓库根目录下的辅助模块
if str(REPO_ROOT) not in sys.path:
	sys.path.insert(0, str(REPO_ROOT))

""" Flash新数据 """

FLASH_VERSION_CHECK_URL = "https://seer.61.com/version/zzz_config.txt"

T_ParamSpec = ParamSpec('T_ParamSpec')
T_Retval = TypeVar('T_Retval')


def run_async_in_sync(
        async_func: Callable[T_ParamSpec, Coroutine[Any, Any, T_Retval]],
        *args: T_ParamSpec.args,
        **kwargs: T_ParamSpec.kwargs,
) -> T_Retval:
    """在同步函数中运行异步函数"""
    loop = asyncio.get_event_loop()
    return loop.run_until_complete(async_func(*args, **kwargs))


def handle_item_xml_info(data: list[dict]) -> dict:
    result = {}
    for obj in data:
        cat_obj = obj["catObj"]
        cat_id = cat_obj["ID"]
        if cat_id not in result:
            cat_obj["item"] = []
            result[cat_id] = cat_obj

        item: Any = obj["itemObj"]
        item["CatID"] = cat_id
        cat_obj["item"].append(item)

    return {"root": add_at_prefix_to_keys({"items": list(result.values())})}


def handle_gold_product_xml_info(data: list[dict]) -> dict:
    def _delete_class(obj: dict) -> dict:
        obj.pop("__class__")
        return obj

    return {"root": add_at_prefix_to_keys({"item": [_delete_class(obj) for obj in data]})}


def handle_skill_xml_info(data: list[dict]) -> dict:
    return {"root": add_at_prefix_to_keys({"item": data})}


AMF3_DATA_HANDLERS = {
    'com.robot.core.config.xml.ItemXMLInfo_xmlClass': handle_item_xml_info,
    'com.robot.core.config.xml.GoldProductXMLInfo_xmlClass': handle_gold_product_xml_info,
    'com.robot.core.config.xml.SkillXMLInfo_xmlClass': handle_skill_xml_info,
}

T = TypeVar('T', bound=dict[str, Any] | list[Any] | Any)


def add_at_prefix_to_keys(data: T) -> T:
    """为字典及嵌套字典中所有的 key 添加@前缀，除非值是列表（但是为列表中的字典添加@前缀）"""
    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            # 为 key 添加@前缀
            new_key = f"@{key}"

            if isinstance(value, list):
                # 如果值是列表，递归处理列表中的每个元素
                result[key] = [add_at_prefix_to_keys(item) for item in value]
            elif isinstance(value, dict):
                # 如果值是字典，递归处理
                result[new_key] = add_at_prefix_to_keys(value)
            else:
                # 其他类型直接赋值
                result[new_key] = value
        return result  # type: ignore
    elif isinstance(data, list):
        # 如果是列表，递归处理每个元素
        return [add_at_prefix_to_keys(item) for item in data]  # type: ignore
    else:
        # 其他类型直接返回
        return data


def dict_to_xml(data: dict) -> str:
    import xmltodict
    return xmltodict.unparse(
        data,
        pretty=True,
        full_document=False
    )


class Platform(ABC):
    VERSION_FILE_NAME = ".version"

    def __init__(self, work_dir: Path) -> None:
        super().__init__()
        self.work_dir = work_dir
        self.version_file_path = work_dir / self.VERSION_FILE_NAME
        self.work_dir.mkdir(parents=True, exist_ok=True)

    @abstractmethod
    def get_remote_version(self) -> str:
        pass

    @abstractmethod
    def get_configs(self) -> None:
        pass

    def get_local_version(self) -> str:
        if not self.version_file_path.exists():
            raise FileNotFoundError(f"{self.version_file_path} 不存在")
        return self.version_file_path.read_text().strip()

    def save_remote_version(self) -> None:
        self.version_file_path.write_text(self.get_remote_version())

    def check_update(self) -> bool:
        try:
            local_version = self.get_local_version()
        except FileNotFoundError:
            return True
        return local_version != self.get_remote_version()

def get_file_hash(data: bytes) -> str:
	return hashlib.sha256(data).hexdigest()

class Flash(Platform):
    def _download_swf_with_retry(self, url: str, max_retries: int = 4) -> bytes:
        """下载 SWF（网络抖动时做有限重试，避免 CI 因瞬时断流失败）。"""
        last_error: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                response = httpx.get(
                    url=url,
                    params={"t": random.uniform(0.01, 0.09)},
                    timeout=30.0,
                )
                response.raise_for_status()
                return response.content
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == max_retries:
                    break
                # 线性退避，给对端连接恢复时间
                time.sleep(attempt * 1.5)
        raise RuntimeError(f"下载失败（已重试 {max_retries} 次）：{url}") from last_error

    @staticmethod
    def extract_configs_from_swf(swf: bytes) -> dict[str, bytes]:
        decompressed = zlib.decompress(swf[7:])
        swf_data = extract_swf_data(decompressed)
        return extract_binary_data(swf_data)

    def _get_coredll_swf(self) -> bytes:
        return self._download_swf_with_retry("https://seer.61.com/dll/RobotCoreDLL.swf")

    def _get_prexml_swf(self) -> bytes:
        return self._download_swf_with_retry("https://seer.61.com/resource/xml/prexml.swf")

    @override
    def get_remote_version(self) -> str:
        coredll_swf = self._get_coredll_swf()
        prexml_swf = self._get_prexml_swf()
        file_hashs = sorted(
            (
                get_file_hash(coredll_swf),
                get_file_hash(prexml_swf)
            )
        )
        # 原来这里用 frozenset：str(frozenset) 的迭代顺序受 PYTHONHASHSEED 影响
        # （每个 python 进程随机），同一份 SWF 会算出两个不同的版本号，
        # 于是 CI 每半小时就多一个只改 .version 的空提交。排序后再拼串才是稳定的。
        return hashlib.sha256("".join(file_hashs).encode()).hexdigest()

    def get_coredll_configs(self) -> None:
        import re

        swf = self._get_coredll_swf()
        swf_configs = self.extract_configs_from_swf(swf)
        for key, value in swf_configs.items():
            if value[:2] == b'\x78\xda':
                print(f"识别到压缩数据 {key}，解压中...")
                value = zlib.decompress(value)
                value = AMF3Reader(value).read_object()
                if handler := AMF3_DATA_HANDLERS.get(key):
                    value = handler(value)
                value = dict_to_xml(value)
                value = value.encode("utf-8")
            filename = re.sub(
                r'(_?(xmlclass|xmlcls)|com.robot.core.)', '', key, flags=re.IGNORECASE
            )
            filename = filename.strip('_')
            Path(f"{self.work_dir}/{filename}.xml").write_bytes(value)
    
    def get_prexml_configs(self) -> None:
        import zipfile
        import io

        swf = self._get_prexml_swf()
        prexml_dir = Path(self.work_dir) / "prexml"
        prexml_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(swf)) as zip_file:
            for file_info in zip_file.infolist():
                xml_data = zip_file.read(file_info)
                filename = prexml_dir / file_info.filename
                filename.write_bytes(xml_data)

    @override
    def get_configs(self) -> None:
        self.get_coredll_configs()
        self.get_prexml_configs()


async def download_data_async(
        tasks: list[DownloadTask],
        output_dir: Path = Path("."),
        max_concurrency: int = 20,
        max_retries: int = 2,
        **client_kwargs: Any,
) -> None:
    async with (
        asyncio.Semaphore(max_concurrency),
        httpx.AsyncClient(**client_kwargs) as client,
    ):
        for url, filename in tasks:
            file_path = output_dir / filename
            file_path.parent.mkdir(parents=True, exist_ok=True)
            attempt = 0
            backoff_seconds = 0.5
            while True:
                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    file_path.write_bytes(response.content)
                    break
                except httpx.HTTPStatusError as e:
                    print(f"{url} 下载失败，状态码：{e.response.status_code}")
                    break
                except httpx.HTTPError as e:
                    attempt += 1
                    if attempt > max_retries:
                        raise e
                    await asyncio.sleep(backoff_seconds)
                    backoff_seconds *= 2

    print(f"下载完成：{output_dir}, 共下载 {len(tasks)} 个文件")



""" Unity新数据 """

# === 可配置参数 ===
REMOTE_BASE = "https://newseer.61.com/Assets/StandaloneWindows64/ConfigPackage/"
PACKAGE_NAME = "ConfigPackage"
LOCAL_BASE = str(PLUGIN_BASE_DIR)
BUNDLE_DIR = os.path.join(LOCAL_BASE, "pgame_configs_bytes")
EXPORT_DIR = os.path.join(LOCAL_BASE, "新数据")
TARGET_TEXTASSET_NAMES = [
    "moves",
    "buff",
    "effectIcon",
    "effectDes",
    "effectbuff",
    "effectag",
    "effectInfo",
    "petbook",
    "skill_effect",
    "move_stones",
    "monsters",
    "addmoves",
    "awakendetail",
    "mintmark",
    "skillTypes",
    "sp_hide_moves",
    "petEffectIcon",
    "pet_advance",
    "pet_skin",
    "gems",
    "itemsOptimizeCat",
    "itemsTip",
    "achievements",
    "suit",
    "equip",
    "signIcon_fight",
    "battle_effects",
    "pet_skin_rewardtype",
    "pet_skin_poly",
    "JackPotShop",
    "new_se",
    "new_super_design",
    "archivesBook",
    "archivesStory",
    "Fragment",
    "partner",
    "partnerEffectUpgrade",
    "battlepass_shop",
    "sp_hide_moves_shop",
    "exchange_clt",
    "Activity_TimeUpdateConfig",
    "pvp_ban",
    "pvp_ban_expert",
    "pvpCostMode_cost",
]  # 从服务器拉取这些配置的 JSON（不再本地解析 .bytes）

# Windows 服务器挂载的官方 Parse JSON 根路径
UNITY_JSON_SERVER = os.environ.get(
    "UNITY_JSON_SERVER",
    "http://124.222.51.165:7010/unity-json",
).rstrip("/")
# 推导 API 根（用于触发流水线）；可用 UNITY_JSON_API 覆盖
UNITY_JSON_API = os.environ.get(
    "UNITY_JSON_API",
    UNITY_JSON_SERVER[: -len("/unity-json")] if UNITY_JSON_SERVER.endswith("/unity-json") else UNITY_JSON_SERVER,
).rstrip("/")


def _http_get_text(url: str, timeout: int = 30) -> str:
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            res = requests.get(url, timeout=timeout)
            res.raise_for_status()
            return res.text.strip()
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"下载文本失败: {url} ({last_err})")


def get_server_unity_version() -> str:
    """读取服务器 /unity-json 目录已发布的 version1。

    必须读 {UNITY_JSON_SERVER}/version1.txt（由 unity-json 流水线在全部 JSON 就绪后写出），
    不能读 /api/version/version1.txt（那是旧目录 新数据/version1.txt，依赖本脚本推送后才更新，
    先读它会导致版本死锁并空等超时）。
    """
    url = f"{UNITY_JSON_SERVER}/version1.txt"
    res = requests.get(url, timeout=30)
    if res.status_code != 200:
        raise RuntimeError(f"读取服务器 version1 失败: HTTP {res.status_code}: {url}")
    text = res.text.strip()
    if text.startswith("{"):
        text = str(json.loads(text).get("content", "")).strip()
    if not text:
        raise RuntimeError(f"读取服务器 version1 失败: version1 为空: {url}")
    return text


def trigger_server_unity_pipeline() -> bool:
    """CDN 已升版而服务器尚无对应 version1 时，触发一次重跑。"""
    url = f"{UNITY_JSON_API}/api/unity-json/trigger"
    headers = {}
    token = os.environ.get("UNITY_PIPELINE_TOKEN", "").strip()
    if token:
        headers["X-Trigger-Token"] = token
    try:
        res = requests.post(url, headers=headers, timeout=30)
        if res.status_code in (200, 202, 409):
            _log(f"[version] 触发流水线: HTTP {res.status_code} {res.text[:200]}")
            return True
        _log(f"[version] 触发流水线失败: HTTP {res.status_code} {res.text[:200]}")
        return False
    except Exception as e:
        _log(f"[version] 触发流水线异常: {e}")
        return False


def resolve_unity_version1(
    max_wait_sec: int | None = None,
    poll_sec: int | None = None,
) -> str:
    """只认 version1.txt == CDN。

    流水线保证：version1 仅在全部 JSON 就绪后才写出/更新。
    已对齐时立即返回，不读 status、不空等。
    仅当 CDN 已升版而服务器还没有该 version1 时才触发并短轮询等待。
    """
    if max_wait_sec is None:
        max_wait_sec = 600
    env_wait = os.environ.get("UNITY_JSON_WAIT_SEC")
    if env_wait not in (None, ""):
        max_wait_sec = int(env_wait)
    if poll_sec is None:
        poll_sec = 30
    env_poll = os.environ.get("UNITY_JSON_POLL_SEC")
    if env_poll not in (None, ""):
        poll_sec = int(env_poll)
    cdn_ver = get_remote_version()
    _log(f"[version] CDN ConfigPackage = {cdn_ver}")

    server_ver = ""
    triggered = False
    deadline = time.time() + max_wait_sec
    attempt = 0
    while True:
        attempt += 1
        try:
            server_ver = get_server_unity_version()
        except Exception as e:
            server_ver = ""
            _log(f"[version] 读取服务器 version1 失败: {e}")
        _log(f"[version] 服务器 unity-json = {server_ver or '(空)'} (#{attempt})")
        if server_ver and server_ver == cdn_ver:
            _log(f"[version] 已对齐，使用 version1={server_ver}")
            return server_ver

        remaining = deadline - time.time()
        if remaining <= 0:
            break

        if not triggered:
            triggered = True
            trigger_server_unity_pipeline()

        sleep_for = min(poll_sec, max(1, int(remaining)))
        _log(f"[version] 未对齐，{sleep_for}s 后重试（剩余约 {int(remaining)}s）")
        time.sleep(sleep_for)

    raise RuntimeError(
        f"服务器 Unity JSON 版本未对齐 CDN：server={server_ver or '(空)'} cdn={cdn_ver}。"
        "请确认流水线已成功写出 output/version1.txt（应在全部 JSON 完成后才写入）。"
    )


def fetch_all_target_unity_jsons_guarded(expected_version1: str) -> str:
    """拉完后再读一次 version1；变了说明拉的过程中服务器又发布了，重来。"""
    max_rounds = int(os.environ.get("UNITY_JSON_FETCH_ROUNDS", "3"))
    version1 = expected_version1
    for round_i in range(1, max_rounds + 1):
        _log(
            f"从服务器拉取 Unity JSON: {UNITY_JSON_SERVER} "
            f"(version1={version1}, round={round_i})"
        )
        fetch_all_target_unity_jsons()

        try:
            after = get_server_unity_version()
        except Exception as e:
            _log(f"[version] 拉取后复检 version1 失败: {e}")
            after = ""

        if after == version1:
            _log(f"[version] 拉取后复检通过 version1={version1}")
            return version1

        _log(
            f"[version] 拉取期间 version1 变化：expected={version1} after={after or '(空)'}，重对齐"
        )
        version1 = resolve_unity_version1()

    raise RuntimeError(
        f"拉取 Unity JSON 后 version1 仍不稳定（expected 起点={expected_version1}）。"
    )


def _http_get_json(url: str, timeout: int = 60) -> dict:
    last_err: Exception | None = None
    for attempt in range(4):
        try:
            res = requests.get(url, timeout=timeout)
            res.raise_for_status()
            return res.json()
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"下载 JSON 失败: {url} ({last_err})")


def fetch_and_adapt_unity_json(
    name: str,
    dest_path: Path | None = None,
) -> dict:
    """从服务器拉官方 JSON，适配为手册结构后落盘。"""
    url = f"{UNITY_JSON_SERVER}/{name}.json"
    official = _http_get_json(url)
    adapted = adapt_official_json(name, official)
    out = dest_path or (data_path / output_filename_for(name))
    write_json(out, adapted)
    print(f"已拉取并适配: {name} -> {out.name}")
    return adapted


def fetch_all_target_unity_jsons() -> None:
    """按 TARGET 列表拉取；再按道具分类拉取 itemsOptimizeCatItems* / itemsTip。"""
    ensure_dir(str(data_path))
    for name in TARGET_TEXTASSET_NAMES:
        if name in ("petbook", "addmoves"):
            # petbook / addmoves 仍走 Flash 或其它路径，服务器有则顺带拉
            try:
                fetch_and_adapt_unity_json(name)
            except Exception as e:
                print(f"[skip] {name}: {e}")
            continue
        fetch_and_adapt_unity_json(name)

    # 道具子表：依赖 itemsOptimizeCat 分类 ID
    cat_path = data_path / "itemsOptimizeCat.json"
    if cat_path.exists():
        with open(cat_path, "r", encoding="utf-8") as f:
            cats = flex_load(f).get("root") or []
        for cat in cats:
            cid = cat.get("ID")
            if cid is None:
                continue
            child = f"itemsOptimizeCatItems{cid}"
            try:
                fetch_and_adapt_unity_json(
                    child, data_path / f"itemsOptimizeCatItems{cid}.json"
                )
            except Exception as e:
                print(f"[warn] 拉取 {child} 失败: {e}")
    try:
        fetch_and_adapt_unity_json("itemsTip")
    except Exception as e:
        print(f"[warn] 拉取 itemsTip 失败: {e}")


# === 可配置参数 ===
IMG_REMOTE_BASE = "https://newseer.61.com/Assets/StandaloneWindows64/DefaultPackage/"
IMG_PACKAGE_NAME = "DefaultPackage"
IMG_LOCAL_BASE = LOCAL_BASE
IMG_BUNDLE_DIR = os.path.join(LOCAL_BASE, "assetbundles")
IMG_EXPORT_DIR = os.path.join(LOCAL_BASE, "新数据")

# === 简单的 BytesReader（小端，字符串长度用 uint16）===
class BytesReader:
    def __init__(self, data: bytes):
        self.f = io.BytesIO(data)

    def _read(self, n: int) -> bytes:
        b = self.f.read(n)
        if len(b) != n:
            raise EOFError("Unexpected EOF")
        return b

    def boolean(self) -> bool:
        return struct.unpack("<B", self._read(1))[0] != 0

    def ReadBoolean(self) -> bool:
        return self.boolean()

    def read_bool(self) -> bool:
        return self.boolean()

    def byte(self) -> int:
        return struct.unpack("<b", self._read(1))[0]

    def ubyte(self) -> int:
        return struct.unpack("<B", self._read(1))[0]

    def ushort(self) -> int:
        return struct.unpack("<H", self._read(2))[0]

    def short(self) -> int:
        return struct.unpack("<h", self._read(2))[0]

    def uint(self) -> int:
        return struct.unpack("<I", self._read(4))[0]

    def int(self) -> int:
        return struct.unpack("<i", self._read(4))[0]

    def ReadSignedInt(self) -> int:
        return self.int()

    def read_i32(self) -> int:
        return self.int()

    def read_u16(self) -> int:
        return self.ushort()

    def ulong(self) -> int:
        # TS 里 long 为 8 字节整型；Python 用有符号 64 位读取
        return struct.unpack("<q", self._read(8))[0]

    def ReadFloat(self) -> float:
        return struct.unpack("<f", self._read(4))[0]

    def text(self) -> str:
        ln = self.ushort()
        if ln == 0:
            return ""
        raw = self._read(ln)
        return raw.decode("utf-8", errors="surrogateescape")

    def ReadUTFBytesWithLength(self) -> str:
        return self.text()

    def ReadUTFBytesWithLength_exact(self) -> str:
        # 兼容调用方可能期望的同名方法（未使用）
        return self.text()

    def read_utf(self, length: int) -> str:
        if length == 0:
            return ""
        raw = self._read(length)
        return raw.decode("utf-8", errors="surrogateescape")

# === 解析 PackageManifest（与 TS 的 YooManifestParser 对齐）===
def parse_package_manifest(buf: bytes):
    r = BytesReader(buf)
    r.uint()  # skip FileVersion 前的占位
    file_version = r.text()
    enable_addressable = r.boolean()
    location_to_lower = r.boolean()
    include_asset_guid = r.boolean()
    output_name_type = r.int()
    package_name = r.text()
    package_version = r.text()

    asset_count = r.int()
    assets = []  # { AssetPath:str, BundleID:int, DependIDs:list[int] }
    for _ in range(asset_count):
        asset_path = r.text()
        bundle_id = r.int()
        dep_count = r.ushort()
        deps = [r.int() for _ in range(dep_count)]
        assets.append({
            "AssetPath": asset_path,
            "BundleID": bundle_id,
            "DependIDs": deps,
        })

    bundle_count = r.int()
    bundles = []  # index 即 BundleID；{ BundleName, UnityCRC, FileHash, FileCRC, FileSize, IsRawFile, LoadMethod, ReferenceIDs }
    for _ in range(bundle_count):
        bundles.append({
            "BundleName": r.text(),
            "UnityCRC": r.uint(),
            "FileHash": r.text(),
            "FileCRC": r.text(),
            "FileSize": r.ulong(),
            "IsRawFile": r.boolean(),
            "LoadMethod": r.byte(),
            "ReferenceIDs": [r.int() for _ in range(r.ushort())],
        })

    return {
        "FileVersion": file_version,
        "PackageName": package_name,
        "PackageVersion": package_version,
        "PackageAssetInfos": assets,
        "BundleList": bundles,
    }

def get_remote_version() -> str:
    url = REMOTE_BASE + f"PackageManifest_{PACKAGE_NAME}.version?t={int(time.time() * 1000)}"
    for attempt in range(1, 5):
        try:
            res = requests.get(url, timeout=20)
            res.raise_for_status()
            return res.text.strip()
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(attempt * 1.5)

def img_get_remote_version() -> str:
    url = IMG_REMOTE_BASE + f"PackageManifest_{IMG_PACKAGE_NAME}.version?t={int(time.time() * 1000)}"
    for attempt in range(1, 5):
        try:
            res = requests.get(url, timeout=20)
            res.raise_for_status()
            return res.text.strip()
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(attempt * 1.5)

def get_remote_manifest_bytes(version: str) -> bytes:
    url = REMOTE_BASE + f"PackageManifest_{PACKAGE_NAME}_{version}.bytes"
    for attempt in range(1, 5):
        try:
            res = requests.get(url, timeout=30)
            res.raise_for_status()
            return res.content
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(attempt * 1.5)

def img_get_remote_manifest_bytes(version: str) -> bytes:
    url = IMG_REMOTE_BASE + f"PackageManifest_{IMG_PACKAGE_NAME}_{version}.bytes"
    for attempt in range(1, 5):
        try:
            res = requests.get(url, timeout=30)
            res.raise_for_status()
            return res.content
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(attempt * 1.5)

def resolve_bundles_for_targets(manifest: dict, targets: list[str]) -> set[int]:
    # 目标名是 TextAsset 的 m_Name（导出时命名为 name.bytes）
    # 经验：AssetPath 通常包含 TextAsset 名；这里做宽松匹配：尾段或等于
    target_set = set(targets)
    bundle_ids = set()
    for a in manifest["PackageAssetInfos"]:
        asset_path = a["AssetPath"]
        name = os.path.splitext(os.path.basename(asset_path))[0]
        # 常见情况：AssetPath 末尾名 == TextAsset 名
        if name in target_set or asset_path.endswith(tuple("/" + t for t in target_set)):
            bundle_ids.add(a["BundleID"])
    return bundle_ids

def download_bundle(hash_str: str) -> bytes:
    # 远程文件按 FileHash 命名（与 TS 逻辑一致）
    url = REMOTE_BASE + hash_str
    with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        return r.content

def img_download_bundle(hash_str: str) -> bytes:
    # 远程文件按 FileHash 命名（与 TS 逻辑一致）
    url = IMG_REMOTE_BASE + hash_str
    with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        return r.content

def ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)

def save_bundle(data: bytes, bundle_name: str):
    ensure_dir(BUNDLE_DIR)
    # 文件名可用 BundleName 或附加 .bundle；UnityPy 目录加载均可识别
    out_path = os.path.join(BUNDLE_DIR, f"{bundle_name}.bundle")
    with open(out_path, "wb") as f:
        f.write(data)

def img_save_bundle(data: bytes, bundle_name: str):
    ensure_dir(IMG_BUNDLE_DIR)
    # 文件名可用 BundleName 或附加 .bundle；UnityPy 目录加载均可识别
    out_path = os.path.join(IMG_BUNDLE_DIR, f"{bundle_name}.bundle")
    with open(out_path, "wb") as f:
        f.write(data)

def export_selected_textassets(names: list[str]):
    ensure_dir(EXPORT_DIR)
    env = UnityPy.load(BUNDLE_DIR)
    wanted = set(names)
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        data = obj.read()
        if data.m_Name in wanted:
            out_path = os.path.join(EXPORT_DIR, f"{data.m_Name}.bytes")
            ensure_dir(os.path.dirname(out_path))
            with open(out_path, "wb") as f:
                f.write(data.m_Script.encode("utf-8", "surrogateescape"))
            print(f"导出: {out_path}")

def safe_filename(name: str) -> str:
    # 只保留字母、数字、下划线和点，其他替换为下划线
    return re.sub(r'[\\/:*?"<>|]', '_', name)

def export_all_png(path: str):
    ensure_dir(path)
    env = UnityPy.load(IMG_BUNDLE_DIR)
    for obj in env.objects:
        if obj.type.name != "Texture2D":
            continue
        tex = obj.read()
        img = tex.image
        if img is None:
            continue
        filename = safe_filename(tex.m_Name) + ".png"
        out_path = os.path.join(path, filename)
        ensure_dir(os.path.dirname(out_path))
        if not os.path.exists(out_path):
            img.save(out_path)
            print(f"导出: {out_path}")
    shutil.rmtree(IMG_BUNDLE_DIR)

def export_all_png_force(path: str):
    ensure_dir(path)
    env = UnityPy.load(IMG_BUNDLE_DIR)
    for obj in env.objects:
        if obj.type.name != "Texture2D":
            continue
        tex = obj.read()
        img = tex.image
        if img is None:
            continue
        filename = safe_filename(tex.m_Name) + ".png"
        out_path = os.path.join(path, filename)
        ensure_dir(os.path.dirname(out_path))
        img.save(out_path)
        print(f"导出: {out_path}")
    shutil.rmtree(IMG_BUNDLE_DIR)

def export_all_png_type(path: str):
    ensure_dir(path)
    env = UnityPy.load(IMG_BUNDLE_DIR)
    for obj in env.objects:
        if obj.type.name != "Sprite":
            continue
        tex = obj.read()
        img = tex.image
        if img is None:
            continue
        filename = safe_filename(tex.m_Name) + ".png"
        out_path = os.path.join(path, filename)
        ensure_dir(os.path.dirname(out_path))
        img.save(out_path)
        print(f"导出: {out_path}")
    shutil.rmtree(IMG_BUNDLE_DIR)

def export_all_png_filter(path: str):
    ensure_dir(path)
    env = UnityPy.load(IMG_BUNDLE_DIR)
    for obj in env.objects:
        if obj.type.name != "Sprite":
            continue
        tex = obj.read()
        img = tex.image
        if img is None:
            continue
        filename = safe_filename(tex.m_Name) + ".png"
        out_path = os.path.join(path, filename)
        ensure_dir(os.path.dirname(out_path))
        if "common_pet_skin_icon" in tex.m_Name and not os.path.exists(out_path):
            img.save(out_path)
            print(f"导出: {out_path}")
    shutil.rmtree(IMG_BUNDLE_DIR)

# ---------------------------------------------------------------- 键名统一
# 两条生成路径（官方 JSON / bytes 兜底）产出的键名不统一（Pascal vs snake），
# 这里统一成 snake_case：写入时归一，读取时用 FlexDict 做大小写不敏感的兜底。

@functools.lru_cache(maxsize=None)
def snake_key(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(name))
    s = re.sub(r"(?<=[A-Z])([A-Z][a-z])", r"_\1", s)
    s = re.sub(r"[-\s]+", "_", s)
    return s.lower().lstrip("_")


_PASCAL_EXCEPTIONS = {"id": "ID", "pet_id": "PetID", "item_id": "ItemID", "move_id": "MoveID"}


def to_pascal_keys(obj):
    """snake → Pascal（旧 App 读的是 Pascal 键，如 ID / LearningLv / Move）。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _PASCAL_EXCEPTIONS:
                nk = _PASCAL_EXCEPTIONS[k]
            else:
                nk = "".join(part[:1].upper() + part[1:] for part in str(k).split("_") if part)
            out[nk] = to_pascal_keys(v)
        return out
    if isinstance(obj, list):
        return [to_pascal_keys(v) for v in obj]
    return obj


def json_text(value, *, style: str = "snake") -> str:
    """写入库的 JSON 列统一出口：snake_case 键 + 确定性键序 + 不转义中文。

    - dict/list → 合法 JSON（sort_keys 保证「同样数据 ⇒ 同样文本」）
    - None → ""（与旧的 str(... or []) 等价）
    - 其它标量 → str(value)，纯文本列行为不变
    """
    if isinstance(value, (dict, list)):
        if style == "pascal":
            payload = to_pascal_keys(value)
        elif style == "asis":
            payload = value
        else:
            payload = to_snake_keys(value)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if value is None:
        return ""
    return str(value)


def to_snake_keys(obj):
    if isinstance(obj, dict):
        return {snake_key(k): to_snake_keys(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_snake_keys(x) for x in obj]
    return obj


class FlexDict(dict):
    """键名统一为 snake_case，同时允许用原来的 Pascal/camel 键读取。"""

    def __init__(self, *args, **kwargs):
        super().__init__()
        src = dict(*args, **kwargs) if (args or kwargs) else {}
        for k, v in src.items():
            dict.__setitem__(self, snake_key(k), v)

    def __getitem__(self, key):
        try:
            return dict.__getitem__(self, key)
        except KeyError:
            return dict.__getitem__(self, snake_key(key))

    def __contains__(self, key):
        return dict.__contains__(self, key) or dict.__contains__(self, snake_key(key))

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default


def flex_load(fp):
    return json.load(fp, object_hook=FlexDict)


def _short_float32(v: float) -> float:
    """把 float32 还原为最短十进制表示，匹配官方 JSON 序列化（如 4.6，而非 4.599999904632568）。"""
    bits = struct.pack("<f", v)
    for p in range(1, 10):
        t = float(f"{v:.{p}g}")
        if struct.pack("<f", t) == bits:
            return t
    return v


def write_json(output_json_path: str, result: dict) -> None:
    os.makedirs(os.path.dirname(output_json_path), exist_ok=True)
    with open(output_json_path, "w", encoding="utf-8") as f:
        json.dump(to_snake_keys(result), f, ensure_ascii=False)
    print(f"导出: {output_json_path}")

def parse_and_dump_pet_advance(input_bytes_path, output_json_path):
    def _read_task(r):
        task = {}
        if r.read_bool():
            advances = {}
            if r.read_bool():
                advances["AdvEffect"] = {
                    "Des": r.ReadUTFBytesWithLength(),
                    "Id": r.ReadSignedInt(),
                }
            advances["AdvType"] = r.ReadSignedInt()
            advances["MonsterId"] = r.ReadSignedInt()
            if r.read_bool():
                race = {}
                if r.read_bool():
                    a = r.ReadSignedInt()
                    race["NewRace"] = [r.ReadSignedInt() for _ in range(a)]
                if r.read_bool():
                    b = r.ReadSignedInt()
                    race["OldRace"] = [r.ReadSignedInt() for _ in range(b)]
                advances["Race"] = race
            if r.read_bool():
                exmove = {"ExtraMoves": r.ReadSignedInt()}
                advances["exMove"] = exmove
            if r.read_bool():
                spmove = {}
                if r.read_bool():
                    c = r.ReadSignedInt()
                    spmove["SpMoves"] = [r.ReadSignedInt() for _ in range(c)]
                advances["spMove"] = spmove
            task["Advances"] = advances
        task["AllProgress"] = r.ReadSignedInt()
        if r.read_bool():
            task["Battle"] = _read_battle(r)
        task["BattleBoss"] = r.ReadSignedInt()
        task["Desc"] = r.ReadUTFBytesWithLength()
        if r.read_bool():
            temp = {}
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["ItemID"] = [r.ReadSignedInt() for _ in range(a)]
            if r.read_bool():
                b = r.ReadSignedInt()
                temp["ProductID"] = [r.ReadSignedInt() for _ in range(b)]
            task["Exchange"] = temp
        task["ID"] = r.ReadSignedInt()
        task["OutItemKey"] = r.ReadSignedInt()
        task["PerCostCoinA"] = r.ReadSignedInt()
        return task
    
    def _read_battle(r):
        battle = {}
        battle["FreeBattleKey"] = r.ReadSignedInt()
        tasks = []
        if r.read_bool():
            n = r.ReadSignedInt()
            for _ in range(n):
                tasks.append(_read_task(r))
        battle["Task"] = tasks
        return battle
    
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {"BackMonsters": {}, "Task": []}}

    if r.read_bool():
        if r.read_bool():
            backmonsters = {}
            if r.read_bool():
                n = r.ReadSignedInt()
                back = []
                for _ in range(n):
                    temp = {}
                    temp["ID"] = r.ReadSignedInt()
                    temp["IsBack"] = r.ReadSignedInt()
                    temp["MonsterId"] = r.ReadSignedInt()
                    temp["PerNeedCoinB"] = r.ReadSignedInt()
                    temp["TaskId"] = r.ReadSignedInt()
                    temp["desc"] = r.ReadUTFBytesWithLength()
                    back.append(temp)
                backmonsters["Back"] = back
            backmonsters["free_cnt"] = r.ReadSignedInt()
            backmonsters["refresh_add_cost"] = r.ReadSignedInt()
            backmonsters["refresh_base_cost"] = r.ReadSignedInt()
            backmonsters["refresh_max_cost"] = r.ReadSignedInt()
            result["root"]["BackMonsters"] = backmonsters
        if r.read_bool():
            n = r.ReadSignedInt()
            task = []
            for _ in range(n):
                task.append(_read_task(r))
            result["root"]["Task"] = task
    write_json(output_json_path, result)

def parse_and_dump_awakendetail(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {"Task": []}}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        if r.read_bool():
            n = r.ReadSignedInt()
            task = []
            for _ in range(n):
                temp = {}
                if r.read_bool():
                    advances = {}
                    if r.read_bool():
                        adveffect = {}
                        adveffect["Des"] = r.ReadUTFBytesWithLength()
                        adveffect["ID"] = r.ReadSignedInt()
                        advances["AdvEffect"] = adveffect
                    advances["AdvType"] = r.ReadSignedInt()
                    advances["MonsterId"] = r.ReadSignedInt()
                    if r.read_bool():
                        race = {}
                        if r.read_bool():
                            a = r.ReadSignedInt()
                            race["NewRace"] = [r.ReadSignedInt() for _ in range(a)]
                        if r.read_bool():
                            b = r.ReadSignedInt()
                            race["OldRace"] = [r.ReadSignedInt() for _ in range(b)]
                        advances["Race"] = race
                    if r.read_bool():
                        exmove = {}
                        exmove["ExtraMoves"] = r.ReadSignedInt()
                        advances["exMove"] = exmove
                    if r.read_bool():
                        spmove = {}
                        if r.read_bool():
                            c = r.ReadSignedInt()
                            spmove["SpvMoves"] = [r.ReadSignedInt() for _ in range(c)]
                        advances["spMove"] = spmove
                    temp["Advances"] = advances
                temp["ID"] = r.ReadSignedInt()
                temp["NewEffID"] = r.ReadSignedInt()
                temp["OldEffID"] = r.ReadSignedInt()
                task.append(temp)
            result["root"]["Task"] = task
    write_json(output_json_path, result)

def parse_and_dump_monsters(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"Monsters": {"Monster": []}}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        if r.read_bool():
            n = r.ReadSignedInt()
            monster = []
            for _ in range(n):
                temp = {}
                temp["Atk"] = r.ReadSignedInt()
                temp["CharacterAttrParam"] = r.ReadSignedInt()
                temp["Combo"] = r.ReadSignedInt()
                temp["Def"] = r.ReadSignedInt()
                temp["DefName"] = r.ReadUTFBytesWithLength()
                temp["EvolvFlag"] = r.ReadSignedInt()
                temp["EvolvesTo"] = r.ReadSignedInt()
                temp["EvolvingLv"] = r.ReadSignedInt()
                temp["ExtraMoves"] = None
                if r.read_bool():
                    extramoves = {"AdvMove": None, "Move": None, "SpMove": None}
                    if r.read_bool():
                        a = r.ReadSignedInt()
                        advmove = []
                        for _ in range(a):
                            a_t = {}
                            a_t["ID"] = r.ReadSignedInt()
                            a_t["LearningLv"] = r.ReadSignedInt()
                            a_t["Rec"] = r.ReadSignedInt()
                            a_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            advmove.append(a_t)
                        extramoves["AdvMove"] = advmove
                    if r.read_bool():
                        b = r.ReadSignedInt()
                        move = []
                        for _ in range(b):
                            m_t = {}
                            m_t["ID"] = r.ReadSignedInt()
                            m_t["LearningLv"] = r.ReadSignedInt()
                            m_t["Rec"] = r.ReadSignedInt()
                            m_t["Tag"] = r.ReadSignedInt()
                            move.append(m_t)
                        extramoves["Move"] = move
                    if r.read_bool():
                        c = r.ReadSignedInt()
                        spmove = []
                        for _ in range(c):
                            s_t = {}
                            s_t["ID"] = r.ReadSignedInt()
                            s_t["LearningLv"] = r.ReadSignedInt()
                            s_t["Rec"] = r.ReadSignedInt()
                            s_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            spmove.append(s_t)
                        extramoves["SpMove"] = spmove
                    temp["ExtraMoves"] = extramoves
                temp["FreeForbidden"] = r.ReadSignedInt()
                temp["Gender"] = r.ReadSignedInt()
                temp["HP"] = r.ReadSignedInt()
                temp["ID"] = r.ReadSignedInt()
                temp["LearnableMoves"] = None
                if r.read_bool():
                    learnablemoves = {"AdvMove": None, "Move": None, "SpMove": None}
                    if r.read_bool():
                        a = r.ReadSignedInt()
                        advmove = []
                        for _ in range(a):
                            a_t = {}
                            a_t["ID"] = r.ReadSignedInt()
                            a_t["LearningLv"] = r.ReadSignedInt()
                            a_t["Rec"] = r.ReadSignedInt()
                            a_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            advmove.append(a_t)
                        learnablemoves["AdvMove"] = advmove
                    if r.read_bool():
                        b = r.ReadSignedInt()
                        move = []
                        for _ in range(b):
                            m_t = {}
                            m_t["ID"] = r.ReadSignedInt()
                            m_t["LearningLv"] = r.ReadSignedInt()
                            m_t["Rec"] = r.ReadSignedInt()
                            m_t["Tag"] = r.ReadSignedInt()
                            move.append(m_t)
                        learnablemoves["Move"] = move
                    if r.read_bool():
                        c = r.ReadSignedInt()
                        spmove = []
                        for _ in range(c):
                            s_t = {}
                            s_t["ID"] = r.ReadSignedInt()
                            s_t["LearningLv"] = r.ReadSignedInt()
                            s_t["Rec"] = r.ReadSignedInt()
                            s_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            spmove.append(s_t)
                        learnablemoves["SpMove"] = spmove
                    temp["LearnableMoves"] = learnablemoves
                temp["Move"] = None
                if r.read_bool():
                    move = {}
                    move["ID"] = r.ReadSignedInt()
                    move["LearningLv"] = r.ReadSignedInt()
                    move["Rec"] = r.ReadSignedInt()
                    move["Tag"] = r.ReadSignedInt()
                    temp["Move"] = move
                temp["PetClass"] = r.ReadSignedInt()
                temp["RealId"] = r.ReadSignedInt()
                temp["ShowExtraMoves"] = None
                if r.read_bool():
                    showextramoves = {"AdvMove": None, "Move": None, "SpMove": None}
                    if r.read_bool():
                        a = r.ReadSignedInt()
                        advmove = []
                        for _ in range(a):
                            a_t = {}
                            a_t["ID"] = r.ReadSignedInt()
                            a_t["LearningLv"] = r.ReadSignedInt()
                            a_t["Rec"] = r.ReadSignedInt()
                            a_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            advmove.append(a_t)
                        showextramoves["AdvMove"] = advmove
                    if r.read_bool():
                        b = r.ReadSignedInt()
                        move = []
                        for _ in range(b):
                            m_t = {}
                            m_t["ID"] = r.ReadSignedInt()
                            m_t["LearningLv"] = r.ReadSignedInt()
                            m_t["Rec"] = r.ReadSignedInt()
                            m_t["Tag"] = r.ReadSignedInt()
                            move.append(m_t)
                        showextramoves["Move"] = move
                    if r.read_bool():
                        c = r.ReadSignedInt()
                        spmove = []
                        for _ in range(c):
                            s_t = {}
                            s_t["ID"] = r.ReadSignedInt()
                            s_t["LearningLv"] = r.ReadSignedInt()
                            s_t["Rec"] = r.ReadSignedInt()
                            s_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            spmove.append(s_t)
                        showextramoves["SpMove"] = spmove
                    temp["ShowExtraMoves"] = showextramoves
                temp["SpAtk"] = r.ReadSignedInt()
                temp["SpDef"] = r.ReadSignedInt()
                temp["SpExtraMoves"] = None
                if r.read_bool():
                    spextramoves = {"AdvMove": None, "Move": None, "SpMove": None}
                    if r.read_bool():
                        a = r.ReadSignedInt()
                        advmove = []
                        for _ in range(a):
                            a_t = {}
                            a_t["ID"] = r.ReadSignedInt()
                            a_t["LearningLv"] = r.ReadSignedInt()
                            a_t["Rec"] = r.ReadSignedInt()
                            a_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            advmove.append(a_t)
                        spextramoves["AdvMove"] = advmove
                    if r.read_bool():
                        b = r.ReadSignedInt()
                        move = []
                        for _ in range(b):
                            m_t = {}
                            m_t["ID"] = r.ReadSignedInt()
                            m_t["LearningLv"] = r.ReadSignedInt()
                            m_t["Rec"] = r.ReadSignedInt()
                            m_t["Tag"] = r.ReadSignedInt()
                            move.append(m_t)
                        spextramoves["Move"] = move
                    if r.read_bool():
                        c = r.ReadSignedInt()
                        spmove = []
                        for _ in range(c):
                            s_t = {}
                            s_t["ID"] = r.ReadSignedInt()
                            s_t["LearningLv"] = r.ReadSignedInt()
                            s_t["Rec"] = r.ReadSignedInt()
                            s_t["Tag"] = r.ReadSignedInt()
                            r.ReadSignedInt()  # discard deprecated lowercase tag
                            spmove.append(s_t)
                        spextramoves["SpMove"] = spmove
                    temp["SpExtraMoves"] = spextramoves
                temp["Spd"] = r.ReadSignedInt()
                temp["Support"] = r.ReadSignedInt()
                temp["Transform"] = r.ReadSignedInt()
                temp["Type"] = r.ReadSignedInt()
                temp["Vip"] = r.ReadSignedInt()
                temp["isFlyPet"] = r.ReadSignedInt()
                temp["isRidePet"] = r.ReadSignedInt()
                monster.append(temp)
            result["Monsters"]["Monster"] = monster
    write_json(output_json_path, result)

def parse_and_dump_mintmark(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"MintMarks": {"MintMark": [], "MintMarkClass": []}}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        if r.read_bool():
            n = r.ReadSignedInt()
            mtmk = []
            for _ in range(n):
                temp = {}
                if r.read_bool():
                    a = r.ReadSignedInt()
                    temp["Arg"] = [r.ReadSignedInt() for _ in range(a)]
                if r.read_bool():
                    b = r.ReadSignedInt()
                    temp["BaseAttriValue"] = [r.ReadSignedInt() for _ in range(b)]
                temp["Connect"] = r.ReadSignedInt()
                temp["Des"] = r.ReadUTFBytesWithLength()
                temp["EffectDes"] = r.ReadUTFBytesWithLength()
                if r.read_bool():
                    c = r.ReadSignedInt()
                    temp["ExtraAttriValue"] = [r.ReadSignedInt() for _ in range(c)]
                temp["Grade"] = r.ReadSignedInt()
                temp["Hide"] = r.ReadSignedInt()
                temp["ID"] = r.ReadSignedInt()
                temp["Level"] = r.ReadSignedInt()
                temp["Max"] = r.ReadSignedInt()
                if r.read_bool():
                    d = r.ReadSignedInt()
                    temp["MaxAttriValue"] = [r.ReadSignedInt() for _ in range(d)]
                temp["MintmarkClass"] = r.ReadSignedInt()
                if r.read_bool():
                    e = r.ReadSignedInt()
                    temp["MonsterID"] = [r.ReadSignedInt() for _ in range(e)]
                if r.read_bool():
                    f = r.ReadSignedInt()
                    temp["MoveID"] = [r.ReadSignedInt() for _ in range(f)]
                temp["Quality"] = r.ReadSignedInt()
                temp["Rare"] = r.ReadSignedInt()
                temp["Rarity"] = r.ReadSignedInt()
                temp["TotalConsume"] = r.ReadSignedInt()
                temp["Type"] = r.ReadSignedInt()
                mtmk.append(temp)
            result["MintMarks"]["MintMark"] = mtmk
        if r.read_bool():
            n = r.ReadSignedInt()
            mtmkc = []
            for _ in range(n):
                temp = {}
                temp["ClassName"] = r.ReadUTFBytesWithLength()
                temp["ID"] = r.ReadSignedInt()
                mtmkc.append(temp)
            result["MintMarks"]["MintMarkClass"] = mtmkc
    write_json(output_json_path, result)

def parse_and_dump_pet_effect_icon(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"data": []}

    if not r.read_bool():
        write_json(output_json_path, result)
        return

    count = r.read_i32()
    for _ in range(count):
        result["data"].append({
            "Desc": r.ReadUTFBytesWithLength(),
            "affectedBoss": r.read_i32(),
            "effecticonid": r.read_i32(),
            "id": r.read_i32(),
            "isAdv": r.read_i32(),
            "petid": r.read_i32(),
        })

    write_json(output_json_path, result)

def parse_and_dump_effect_icon(input_bytes_path, output_json_path):
    # 读取原始二进制
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {"effect": []}}

    # 检查根布尔标志
    if not r.read_bool():
        # 写出空结果
        write_json(output_json_path, result)
        return

    # 检查effect数组存在标志
    if not r.read_bool():
        # 写出空结果
        write_json(output_json_path, result)
        return

    # 读取数组数量
    count = r.read_i32()

    # 循环读取效果图标项（严格按照解析顺序）
    for _ in range(count):
        # 按照解析顺序读取所有字段
        item_id = r.read_i32()  # Id
        analyze = r.ReadUTFBytesWithLength()
        args = r.ReadUTFBytesWithLength()
        come = r.ReadUTFBytesWithLength()

        # 处理可选的des字符串数组
        des = []
        if r.read_bool():
            des_count = r.read_i32()
            des = [r.ReadUTFBytesWithLength() for _ in range(des_count)]

        effect_id = r.read_i32()  # effectId
        icon_id = r.read_i32()  # iconId
        intensify = r.read_i32()  # intensify
        is_adv = r.read_i32()  # isAdv

        # 处理可选的kind整数数组
        kind = []
        if r.read_bool():
            kind_count = r.read_i32()
            kind = [r.read_i32() for _ in range(kind_count)]

        label = r.read_i32()  # label
        limited_type = r.read_i32()  # limitedType

        # 处理可选的petId整数数组
        pet_id = []
        if r.read_bool():
            pet_id_count = r.read_i32()
            pet_id = [r.read_i32() for _ in range(pet_id_count)]

        # 处理可选的specificId整数数组
        specific_id = []
        if r.read_bool():
            specific_id_count = r.read_i32()
            specific_id = [r.read_i32() for _ in range(specific_id_count)]

        # 处理可选的tag字符串数组
        tag = []
        if r.read_bool():
            tag_count = r.read_i32()
            tag = [r.ReadUTFBytesWithLength() for _ in range(tag_count)]

        target = r.read_i32()
        tips = r.ReadUTFBytesWithLength()
        to = r.read_i32()
        type_ = r.read_i32()

        effect_item = {
            "analyze": analyze,
            "args": args,
            "come": come,
            "des": des,
            "tag": tag,
            "tips": tips,
            "kind": kind,
            "pet_id": pet_id,
            "specific_id": specific_id,
            "effect_id": effect_id,
            "icon_id": icon_id,
            "id": item_id,
            "intensify": intensify,
            "is_adv": is_adv,
            "label": label,
            "limited_type": limited_type,
            "target": target,
            "to": to,
            "type": type_,
        }
        result["root"]["effect"].append(effect_item)

    write_json(output_json_path, result)

def parse_and_dump_effect_tag(input_bytes_path, output_json_path):
    # 读取二进制
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"data": []}

    # 对齐解析流程：
    # bool hasData -> int count -> loop(count){ id:int, tag:string(u16+utf8) }
    if r.read_bool():
        count = r.read_i32()
        for _ in range(count):
            item = {
                "id": r.read_i32(),
                "tag": r.ReadUTFBytesWithLength(),
            }
            result["data"].append(item)

    write_json(output_json_path, result)

def parse_and_dump_effect_des(input_bytes_path, output_json_path):
    # 读取原始二进制
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {"item": []}}

    # 对齐 EffectDesParser.parse 的结构
    # 检查根布尔标志
    if not r.read_bool():
        # 如果根标志为假，返回空结构
        pass
    else:
        # 检查item数组存在标志
        if not r.read_bool():
            # 如果item数组标志为假，返回空结构
            pass
        else:
            # 读取数组数量
            count = r.read_i32()

            # 循环读取效果描述项（严格按照C#解析顺序）
            for _ in range(count):
                item = {
                    "desc": r.read_utf(r.read_u16()),  # desc: 先读长度再读字符串
                    "icon": r.read_i32(),  # icon
                    "id": r.read_i32(),  # id
                    "kind": r.read_i32(),  # kind
                    "kinddes": r.read_utf(r.read_u16()),  # kinddes: 先读长度再读字符串
                    "link": r.read_utf(r.read_u16()),  # link: 先读长度再读字符串
                    "monster": r.read_utf(r.read_u16()),  # monster: 先读长度再读字符串
                    "tab": r.read_i32(),  # tab
                }
                result["root"]["item"].append(item)

    write_json(output_json_path, result)

def parse_and_dump_effect_buff(input_bytes_path, output_json_path):
    # 读取原始二进制
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {"Buff": []}}

    # 对齐 EffectDesParser.parse 的结构
    # 检查根布尔标志
    if not r.read_bool():
        # 如果根标志为假，返回空结构
        pass
    else:
        # 检查item数组存在标志
        if not r.read_bool():
            # 如果item数组标志为假，返回空结构
            pass
        else:
            # 读取数组数量
            count = r.read_i32()

            # 循环读取效果描述项（严格按照C#解析顺序）
            for _ in range(count):
                item = {
                    "Desc": r.read_utf(r.read_u16()),
                    "ID": r.read_i32(),
                    "Kind": r.read_i32(),
                    "Name": r.read_utf(r.read_u16()),
                }
                result["root"]["Buff"].append(item)

    write_json(output_json_path, result)

def parse_and_dump_moves(input_bytes_path, output_json_path):
    # 读取原始二进制
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": None}

    # 对齐 MovesParser.parse 的结构
    # root: _MovesTbl | None
    if r.ReadBoolean():  # 是否存在 MovesTbl
        moves_tbl = {"moves": None}

        if r.ReadBoolean():  # 是否存在 Moves
            moves = {"move": [], "text": ""}

            # 是否存在 Move 数组
            if r.ReadBoolean():
                move_count = r.ReadSignedInt()
                for _ in range(move_count):
                    move_item = {
                        "accuracy": r.ReadSignedInt(),
                        "atk_num": r.ReadSignedInt(),
                        "atk_type": r.ReadSignedInt(),
                        "category": r.ReadSignedInt(),
                        "crit_rate": r.ReadSignedInt(),

                        "friend_side_effect": [],
                        "friend_side_effect_arg": [],

                        "id": 0,
                        "max_pp": 0,
                        "mon_id": 0,
                        "must_hit": 0,
                        "name": "",
                        "power": 0,
                        "priority": 0,

                        "side_effect": [],
                        "side_effect_arg": [],

                        "soercemove": 0,
                        "type": 0,
                        "info": "",
                        "ordinary": 0,
                    }

                    # 可选 friend_side_effect 数组
                    if r.ReadBoolean():
                        n = r.ReadSignedInt()
                        move_item["friend_side_effect"] = [r.ReadSignedInt() for _ in range(n)]

                    # 可选 friend_side_effect_arg 数组
                    if r.ReadBoolean():
                        n = r.ReadSignedInt()
                        move_item["friend_side_effect_arg"] = [r.ReadSignedInt() for _ in range(n)]

                    # 基础字段
                    move_item["id"] = r.ReadSignedInt()
                    move_item["max_pp"] = r.ReadSignedInt()
                    move_item["mon_id"] = r.ReadSignedInt()
                    move_item["must_hit"] = r.ReadSignedInt()
                    move_item["name"] = r.ReadUTFBytesWithLength()
                    move_item["power"] = r.ReadSignedInt()
                    move_item["priority"] = r.ReadSignedInt()

                    # 可选 side_effect 数组
                    if r.ReadBoolean():
                        n = r.ReadSignedInt()
                        move_item["side_effect"] = [r.ReadSignedInt() for _ in range(n)]

                    # 可选 side_effect_arg 数组
                    if r.ReadBoolean():
                        n = r.ReadSignedInt()
                        move_item["side_effect_arg"] = [r.ReadSignedInt() for _ in range(n)]

                    # 剩余字段
                    move_item["soercemove"] = r.ReadSignedInt()
                    move_item["type"] = r.ReadSignedInt()
                    move_item["info"] = r.ReadUTFBytesWithLength()
                    move_item["ordinary"] = r.ReadSignedInt()

                    moves["move"].append(move_item)

            # 末尾附带的文本
            moves["text"] = r.ReadUTFBytesWithLength()
            moves_tbl["moves"] = moves

        result["root"] = moves_tbl

    pos = r.f.tell()
    if pos != len(data):
        raise ValueError(f"moves 结构不匹配：解析到 {pos}/{len(data)} 字节")

    write_json(output_json_path, result)

def parse_and_dump_effect_info(input_bytes_path, output_json_path):
    # 读取原始二进制
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {"effect": [], "param_type": []}}

    # 检查根布尔标志
    if not r.read_bool():
        # 如果根标志为 False，返回空结构
        pass
    else:
        # 读取 Effect 数组
        if r.read_bool():
            effect_count = r.read_i32()
            for _ in range(effect_count):
                # 按照 C# 解析顺序读取字段
                analyze = r.ReadUTFBytesWithLength()
                args_num = r.read_i32()  # argsNum
                effect_id = r.read_i32()  # id
                info = r.ReadUTFBytesWithLength()
                key = r.ReadUTFBytesWithLength()

                # 处理可选的 param 数组
                param = []
                if r.read_bool():
                    param_count = r.read_i32()
                    param = [r.read_i32() for _ in range(param_count)]

                type_ = r.read_i32()  # type
                effect_item = {
                    "analyze": analyze,
                    "info": info,
                    "param": param,
                    "args_num": args_num,
                    "id": effect_id,
                    "key": key,
                    "type": type_,
                }
                result["root"]["effect"].append(effect_item)

        # 读取 ParamType 数组
        if r.read_bool():
            param_type_count = r.read_i32()
            for _ in range(param_type_count):
                param_type_item = {
                    "id": r.read_i32(),
                    "params": r.ReadUTFBytesWithLength(),
                }
                result["root"]["param_type"].append(param_type_item)

    write_json(output_json_path, result)

def parse_and_dump_skill_effect(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"data": []}

    # 检查根布尔标志
    if not r.read_bool():
        # 如果根标志为 False，返回空结构
        pass
    else:
        count = r.ReadSignedInt()
        for _ in range(count):
            item = {
                "Bosseffective": r.ReadSignedInt(),
                "argsNum": r.ReadSignedInt(),
                "formattingAdjustment": r.ReadUTFBytesWithLength(),
                "id": r.ReadSignedInt(),
                "ifTextItalic": r.ReadUTFBytesWithLength(),
                "info": r.ReadUTFBytesWithLength(),
                "isif": r.ReadSignedInt(),
                "tagA": r.ReadUTFBytesWithLength(),
                "tagAboss": r.ReadSignedInt(),
                "tagB": r.ReadUTFBytesWithLength(),
                "tagBboss": r.ReadSignedInt(),
                "tagC": r.ReadUTFBytesWithLength(),
                "tagCboss": r.ReadSignedInt(),
            }
            result["data"].append(item)

    write_json(output_json_path, result)

def parse_and_dump_skilltypes(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        if r.read_bool():
            n = r.ReadSignedInt()
            item = []
            for _ in range(n):
                temp = {}
                temp["att"] = r.ReadUTFBytesWithLength()
                temp["cn"] = r.ReadUTFBytesWithLength()
                if r.read_bool():
                    a = r.ReadSignedInt()
                    temp["en"] = [r.ReadUTFBytesWithLength() for _ in range(a)]
                temp["id"] = r.ReadSignedInt()
                temp["is_dou"] = r.ReadSignedInt()
                item.append(temp)
            result["root"] = item
    write_json(output_json_path, result)

def _parse_sp_hide_moves(data, has_newse):
    """按指定结构解析 sp_hide_moves.bytes。

    has_newse=True 对应 2026-11-19 起的新版结构：``ISpMovesItem`` 在 ``movetype``
    之后新增了 ``int newse`` 字段（只有新条目的值非 0，老条目为 0）。
    旧版 bytes 没有该字段。解析后必须刚好消费完整个 buffer，否则视为结构不匹配。
    """
    r = BytesReader(data)
    result = {"root": {"ShowMoves": [], "SpMoves": []}}

    def read_items():
        n = r.ReadSignedInt()
        items = []
        for _ in range(n):
            temp = {}
            temp["id"] = r.ReadSignedInt()
            temp["item"] = r.ReadSignedInt()
            temp["itemname"] = r.ReadUTFBytesWithLength()
            temp["itemnumber"] = r.ReadSignedInt()
            temp["monster"] = r.ReadSignedInt()
            temp["moves"] = r.ReadSignedInt()
            temp["movesname"] = r.ReadUTFBytesWithLength()
            temp["movetype"] = r.ReadSignedInt()
            if has_newse:
                # ISpMovesItem.newse（movetype 之后，单个 int）
                temp["newse"] = r.ReadSignedInt()
            items.append(temp)
        return items

    # 检查根布尔标志
    if r.read_bool():
        if r.read_bool():
            result["root"]["ShowMoves"] = read_items()
        if r.read_bool():
            result["root"]["SpMoves"] = read_items()

    pos = r.f.tell()
    if pos != len(data):
        raise ValueError(f"sp_hide_moves 结构不匹配：解析到 {pos}/{len(data)} 字节")
    return result


def parse_and_dump_sp_hide_moves(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    # 新版每条多一个 int(newse)，旧版没有：先按新版解析，失败再回退旧版，
    # 这样新旧两种 bytes 都能解析（本地缓存的旧 bytes 不会被卡住）。
    last_err = None
    for has_newse in (True, False):
        try:
            result = _parse_sp_hide_moves(data, has_newse)
            break
        except (EOFError, ValueError, struct.error) as e:
            last_err = e
    else:
        raise ValueError(f"sp_hide_moves.bytes 解析失败（新旧结构均不匹配）: {last_err}")

    write_json(output_json_path, result)

def parse_and_dump_pvp_ban(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        n = r.ReadSignedInt()
        item = []
        for _ in range(n):
            temp = {}
            temp["id"] = r.ReadSignedInt()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["name"] = [r.ReadSignedInt() for _ in range(a)]
            temp["quantity"] = r.ReadSignedInt()
            temp["subkey"] = r.ReadSignedInt()
            temp["type"] = r.ReadSignedInt()
            item.append(temp)
        result["root"] = item
    write_json(output_json_path, result)

def parse_and_dump_pvp_ban_expert(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        data = []
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["id"] = r.ReadSignedInt()
            temp["name"] = r.ReadUTFBytesWithLength()
            temp["quantity"] = r.ReadSignedInt()
            temp["reward"] = r.ReadUTFBytesWithLength()
            temp["seasonopen"] = r.ReadSignedInt()
            temp["subkey_month"] = r.ReadSignedInt()
            temp["subkey_total"] = r.ReadSignedInt()
            temp["type"] = r.ReadSignedInt()
            data.append(temp)
        result["root"] = data
    write_json(output_json_path, result)

def parse_and_dump_pvp_vote(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        data = []
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["id"] = r.ReadSignedInt()
            temp["name"] = r.ReadUTFBytesWithLength()
            temp["number"] = r.ReadSignedInt()
            temp["oldresult"] = r.ReadUTFBytesWithLength()
            temp["ranklimit1"] = r.ReadSignedInt()
            temp["ranklimit2"] = r.ReadSignedInt()
            temp["result"] = r.ReadUTFBytesWithLength()
            temp["subkey"] = r.ReadSignedInt()
            temp["time1"] = r.ReadSignedInt()
            temp["time2"] = r.ReadSignedInt()
            temp["type"] = r.ReadSignedInt()
            data.append(temp)
        result["root"] = data
    write_json(output_json_path, result)

def parse_and_dump_pvp_cost_mode_cost(input_bytes_path, output_json_path):
    # 结构（对齐 seer-unity-game-logic-dll 的 IPvpCostModeCostInfo）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   cost:int32, id:int32, name:str(u16), pet:str(u16),
    #   subkeyMonth:int32, subkeyTotal:int32, time:str(u16)
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["cost"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            temp["name"] = r.ReadUTFBytesWithLength()
            temp["pet"] = r.ReadUTFBytesWithLength()
            temp["subkeyMonth"] = r.ReadSignedInt()
            temp["subkeyTotal"] = r.ReadSignedInt()
            temp["time"] = r.ReadUTFBytesWithLength()
            result["root"].append(temp)
    write_json(output_json_path, result)

def parse_and_dump_pet_skin(input_bytes_path, output_json_path):
    # 结构（根据样例十六进制推断）：
    # root_exists: bool
    # count: int32
    # repeat count times:
    #   text: string (u16 length + utf8 bytes)  ← 富文本，如 <indent=...>
    #   a:int32, b:int32, c:int32, d:int32, id:int32  ← 仅保留 id
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        if r.read_bool():
            n = r.ReadSignedInt()
            skin = []
            for _ in range(n):
                temp = {}
                temp["Go"] = r.ReadUTFBytesWithLength()
                temp["GoType"] = r.ReadUTFBytesWithLength()
                temp["ID"] = r.ReadSignedInt()
                temp["Jumptarget"] = r.ReadSignedInt()
                temp["MonID"] = r.ReadSignedInt()
                temp["Name"] = r.ReadUTFBytesWithLength()
                if r.read_bool():
                    nn = r.ReadSignedInt()
                    skinkind = []
                    for _ in range(nn):
                        t = {}
                        t["ID"] = r.ReadSignedInt()
                        t["LifeTime"] = r.ReadSignedInt()
                        t["SkinType"] = r.ReadSignedInt()
                        t["Type"] = r.ReadSignedInt()
                        t["Year"] = r.ReadSignedInt()
                        skinkind.append(t)
                    temp["SkinKind"] = skinkind
                temp["Type"] = r.ReadSignedInt()
                skin.append(temp)
            result["root"] = skin
    write_json(output_json_path, result)

def parse_and_dump_gem(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"gems": {"gem": []}}

    if r.read_bool():
        if r.read_bool():
            n = r.ReadSignedInt()
            gem = []
            for _ in range(n):
                temp = {}
                temp["category"] = r.ReadSignedInt()
                temp["decompose_prob"] = r.ReadSignedInt()
                temp["des"] = r.ReadUTFBytesWithLength()
                temp["equit_lv1_cnt1"] = r.ReadSignedInt()
                temp["gid"] = r.ReadSignedInt()
                temp["lv"] = r.ReadSignedInt()
                temp["name"] = r.ReadUTFBytesWithLength()
                skille = []
                if r.read_bool():
                    nn = r.ReadSignedInt()
                    for _ in range(nn):
                        t = {}
                        if r.read_bool():
                            t["effect_id"] = r.ReadSignedInt()
                            param = []
                            if r.read_bool():
                                a = r.ReadSignedInt()
                                param = [r.ReadSignedInt() for _ in range(a)]
                                t["param"] = param
                        skille.append({"effect": t})
                temp["skill_effects"] = skille
                temp["upgrade_gem_id"] = r.ReadSignedInt()
                gem.append(temp)
            result["gems"]["gem"] = gem
    write_json(output_json_path, result)

def parse_and_dump_item(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()
    r = BytesReader(data)
    result = {"root": []}
    if r.read_bool():
        n = r.ReadSignedInt()
        cats = []
        for _ in range(n):
            temp = {}
            temp["DbCatID"] = r.ReadSignedInt()
            temp["ID"] = r.ReadSignedInt()
            temp["Max"] = r.ReadSignedInt()
            temp["Name"] = r.ReadUTFBytesWithLength()
            temp["url"] = r.ReadUTFBytesWithLength()
            cats.append(temp)
        result["root"] = cats
    write_json(output_json_path, result)

    ttnid = []
    ttn = []
    for i in result["root"]:
        ttnid.append(i["ID"])
        ttn.append("itemsOptimizeCatItems" + str(i["ID"]))
        
    manifest_bytes = get_remote_manifest_bytes(version1)
    manifest = parse_package_manifest(manifest_bytes)
    bundle_ids = resolve_bundles_for_targets(manifest, ttn)
    for bid in bundle_ids:
        b = manifest["BundleList"][bid]
        data = download_bundle(b["FileHash"])
        save_bundle(data, b["BundleName"])
    export_selected_textassets(ttn)

    for i in ttnid:
        with open(data_path / f"itemsOptimizeCatItems{i}.bytes", "rb") as f:
            data = f.read()

        r = BytesReader(data)
        resul = {"root": []}

        if r.read_bool():
            n = r.ReadSignedInt()
            items = []
            for _ in range(n):
                temp = {}
                match i:
                    case 0:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["LifeTime"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 1:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["LifeTime"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["RepairPrice"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["VipOnly"] = r.ReadSignedInt()
                        temp["actionDir"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["isSpecial"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["speed"] = _short_float32(r.ReadFloat())
                        temp["type"] = r.ReadUTFBytesWithLength()
                        temp["wd"] = r.ReadSignedInt()
                    case 2:
                        temp["Color"] = r.ReadUTFBytesWithLength()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["Texture"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                    case 3:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["EvRemove"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["IncreMonLvTo"] = r.ReadSignedInt()
                        temp["ItemType"] = r.ReadSignedInt()
                        temp["LimitPetClass"] = r.ReadUTFBytesWithLength()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["PP"] = r.ReadSignedInt()
                        temp["Price"] = r.ReadSignedInt()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["VipOnly"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 4:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["VipOnly"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 5:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["VipOnly"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 6:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 7:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["hideNum"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 8:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 9:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 10:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 11:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["NeedLv"] = r.ReadSignedInt()
                        temp["Rank"] = r.ReadSignedInt()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["Type"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 12:
                        temp["ExchangeId"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["TargetId"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 13:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["VipOnly"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["isSpecial"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["speed"] = _short_float32(r.ReadFloat())
                        temp["type"] = r.ReadUTFBytesWithLength()
                        temp["wd"] = r.ReadSignedInt()
                    case 14:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 15:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 16:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 17:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["ExchangeId"] = r.ReadSignedInt()
                        temp["ExchangeOutCnt"] = r.ReadUTFBytesWithLength()
                        temp["ExchangeOutId"] = r.ReadUTFBytesWithLength()
                        temp["ExchangeType"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["ItemType"] = r.ReadSignedInt()
                        temp["LifeTime"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["SkinId"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["TargetId"] = r.ReadSignedInt()
                        temp["UseEnd"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                        temp["hideNum"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 18:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 19:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 20:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 21:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 22:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["catID"] = r.ReadSignedInt()
                    case 23:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["ExchangeOutCnt"] = r.ReadUTFBytesWithLength()
                        temp["ExchangeOutId"] = r.ReadUTFBytesWithLength()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["LifeTime"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["icon"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 24:
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 25:
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["LifeTime"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 26:
                        temp["ID"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Rarity"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 27:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["IsMidle"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["Tradability"] = r.ReadSignedInt()
                        temp["VipTradability"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["wd"] = r.ReadSignedInt()
                    case 28 | 29 | 30:
                        temp["Bean"] = r.ReadSignedInt()
                        temp["Hide"] = r.ReadSignedInt()
                        temp["ID"] = r.ReadSignedInt()
                        temp["LifeTime"] = r.ReadSignedInt()
                        temp["Max"] = r.ReadSignedInt()
                        temp["Name"] = r.ReadUTFBytesWithLength()
                        temp["Price"] = r.ReadSignedInt()
                        temp["RepairPrice"] = r.ReadSignedInt()
                        temp["Sort"] = r.ReadSignedInt()
                        temp["UseMax"] = r.ReadSignedInt()
                        temp["VipOnly"] = r.ReadSignedInt()
                        temp["actionDir"] = r.ReadSignedInt()
                        temp["catID"] = r.ReadSignedInt()
                        temp["isSpecial"] = r.ReadSignedInt()
                        temp["purpose"] = r.ReadSignedInt()
                        temp["speed"] = r.ReadSignedInt()
                        temp["type"] = r.ReadUTFBytesWithLength()
                        temp["wd"] = r.ReadSignedInt()
                items.append(temp)
            resul["root"] = items
        write_json(data_path / f"itemsOptimizeCatItems{i}.json", resul)
            
    with open(data_path / f"itemsTip.bytes", "rb") as f:
        data = f.read()
    r = BytesReader(data)
    resu = {"root": []}
    if r.read_bool():
        if r.read_bool():
            n = r.ReadSignedInt()
            item = []
            for _ in range(n):
                temp = {}
                temp["des"] = r.ReadUTFBytesWithLength()
                temp["id"] = r.ReadSignedInt()
                item.append(temp)
            resu["root"] = item
    write_json(data_path / f"itemsTip.json", resu)

def parse_and_dump_achievements(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        if r.read_bool():
            n = r.ReadSignedInt()
            type = []
            for _ in range(n):
                temp = {}
                branches = []
                if r.read_bool():
                    a = r.ReadSignedInt()
                    for _ in range(a):
                        branch = []
                        if r.read_bool():
                            b = r.ReadSignedInt()
                            for _ in range(b):
                                t = {}
                                t["Desc"] = r.ReadUTFBytesWithLength()
                                t["ID"] = r.ReadSignedInt()
                                t["IsSingle"] = r.ReadSignedInt()
                                rule = []
                                if r.read_bool():
                                    c = r.ReadSignedInt()
                                    for _ in range(c):
                                        tt = {}
                                        tt["AbilityTitle"] = r.ReadSignedInt()
                                        tt["AchievementPoint"] = r.ReadSignedInt()
                                        tt["Desc"] = r.ReadUTFBytesWithLength()
                                        tt["ID"] = r.ReadSignedInt()
                                        tt["SpeNameBonus"] = r.ReadSignedInt()
                                        tt["Threshold"] = r.ReadUTFBytesWithLength()
                                        tt["abtext"] = r.ReadUTFBytesWithLength()
                                        tt["achName"] = r.ReadUTFBytesWithLength()
                                        tt["hide"] = r.ReadSignedInt()
                                        tt["proicon"] = r.ReadSignedInt()
                                        tt["title"] = r.ReadUTFBytesWithLength()
                                        tt["titleColor"] = r.ReadUTFBytesWithLength()
                                        rule.append(tt)
                                t["Rule"] = rule
                                t["_text"] = r.ReadUTFBytesWithLength()
                                t["isShowPro"] = r.ReadSignedInt()
                                branch.append(t)
                            # 与官方/适配 JSON 一致：Branches[].Branch[]
                            branches.append({"Branch": branch})
                temp["Branches"] = branches
                temp["Desc"] = r.ReadUTFBytesWithLength()
                temp["ID"] = r.ReadSignedInt()
                type.append(temp)
            result["root"] = type
    write_json(output_json_path, result)

def parse_and_dump_suit(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        if r.read_bool():
            n = r.ReadSignedInt()
            item = []
            for _ in range(n):
                temp = {}
                cloths = []
                if r.read_bool():
                    nn = r.ReadSignedInt()
                    for _ in range(nn):
                        cloths.append(r.ReadSignedInt())
                temp["cloths"] = cloths
                temp["id"] = r.ReadSignedInt()
                temp["name"] = r.ReadUTFBytesWithLength()
                temp["suitdes"] = r.ReadUTFBytesWithLength()
                temp["tranSpeed"] = r.ReadFloat()
                temp["transform"] = r.ReadSignedInt()
                item.append(temp)
            result["root"] = item
    write_json(output_json_path, result)

def parse_and_dump_equip(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if r.read_bool():
        if r.read_bool():
            n = r.ReadSignedInt()
            equip = []
            for _ in range(n):
                temp = {}
                temp["Desc"] = r.ReadUTFBytesWithLength()
                temp["ItemID"] = r.ReadSignedInt()
                temp["Name"] = r.ReadUTFBytesWithLength()
                temp["Quality"] = r.ReadSignedInt()
                rank = []
                if r.read_bool():
                    nn = r.ReadSignedInt()
                    for _ in range(nn):
                        tt = {}
                        tt["Desc"] = r.ReadUTFBytesWithLength()
                        tt["Lv"] = r.ReadSignedInt()
                        rank.append(tt)
                temp["Rank"] = rank
                temp["SuitID"] = r.ReadSignedInt()
                equip.append(temp)
            result["root"] = equip
    write_json(output_json_path, result)

def parse_and_dump_buff(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"data": []}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["Desc"] = r.ReadUTFBytesWithLength()
            temp["Tag"] = r.ReadUTFBytesWithLength()
            temp["desc_tag"] = r.ReadUTFBytesWithLength()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["icon"] = [r.ReadSignedInt() for _ in range(a)]
            temp["icontype"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            result["data"].append(temp)

    write_json(output_json_path, result)

def _parse_sign_icon_fight(data, has_args_type):
    """解析 signIcon_fight.bytes。

    2026-12-17 版 IItemItem 在 NumDes 之后、className 之前新增了
    int argsType；旧版没有该字段。解析后必须刚好消费完整个 buffer，
    否则视为结构不匹配。
    """
    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    r.read_bool()
    if r.read_bool():
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["Des"] = r.ReadUTFBytesWithLength()
            temp["NumDes"] = r.ReadUTFBytesWithLength()
            if has_args_type:
                temp["argsType"] = r.ReadSignedInt()
            temp["className"] = r.ReadUTFBytesWithLength()
            temp["dec"] = r.ReadUTFBytesWithLength()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["frame"] = [r.ReadUTFBytesWithLength() for _ in range(a)]
            temp["id"] = r.ReadSignedInt()
            temp["isShowNum"] = r.ReadSignedInt()
            if r.read_bool():
                b = r.ReadSignedInt()
                temp["showmonster"] = [r.ReadUTFBytesWithLength() for _ in range(b)]
            temp["showtime"] = r.ReadSignedInt()
            temp["sort"] = r.ReadSignedInt()
            if r.read_bool():
                c = r.ReadSignedInt()
                temp["spDes"] = [r.ReadUTFBytesWithLength() for _ in range(c)]
            if r.read_bool():
                d = r.ReadSignedInt()
                temp["spicon"] = [r.ReadUTFBytesWithLength() for _ in range(d)]
            if r.read_bool():
                e = r.ReadSignedInt()
                temp["sptips"] = [r.ReadUTFBytesWithLength() for _ in range(e)]
            temp["tips"] = r.ReadUTFBytesWithLength()
            result["root"].append(temp)

    pos = r.f.tell()
    if pos != len(data):
        raise ValueError(f"signIcon_fight 结构不匹配：解析到 {pos}/{len(data)} 字节")
    return result


def parse_and_dump_signIcon_fight(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    # 新版每条多一个 int(argsType)，旧版没有：先按新版解析，失败再回退旧版。
    last_err = None
    for has_args_type in (True, False):
        try:
            result = _parse_sign_icon_fight(data, has_args_type)
            break
        except (EOFError, ValueError, struct.error) as e:
            last_err = e
    else:
        raise ValueError(f"signIcon_fight.bytes 解析失败（新旧结构均不匹配）: {last_err}")

    write_json(output_json_path, result)

def parse_and_dump_battle_effects(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            tmp = []
            if r.read_bool():
                a = r.ReadSignedInt()
                for _ in range(a):
                    # 字段名与官方 Parse / db_effectDes 一致（PascalCase）
                    t = {}
                    t["Ctrl"] = r.ReadSignedInt()
                    t["Dependent"] = r.ReadSignedInt()
                    t["Derivation"] = r.ReadSignedInt()
                    t["Efftype"] = r.ReadSignedInt()
                    t["ID"] = r.ReadSignedInt()
                    t["Name"] = r.ReadUTFBytesWithLength()
                    t["Restriction"] = r.ReadSignedInt()
                    t["Unctrl"] = r.ReadSignedInt()
                    t["Undependent"] = r.ReadSignedInt()
                    t["Underivation"] = r.ReadSignedInt()
                    t["Unrestriction"] = r.ReadSignedInt()
                    t["Unweaken"] = r.ReadSignedInt()
                    t["Weaken"] = r.ReadSignedInt()
                    tmp.append(t)
            temp["SubEffect"] = tmp
            temp["Type"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_pet_skin_rewardtype(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["id"] = r.ReadSignedInt()
            temp["name"] = r.ReadUTFBytesWithLength()
            temp["sort"] = r.ReadSignedInt()
            temp["subtype"] = r.ReadSignedInt()
            temp["subtypename"] = r.ReadUTFBytesWithLength()
            temp["type"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)


def parse_and_dump_pet_skin_poly(input_bytes_path, output_json_path):
    """解析 pet_skin_poly.bytes（精灵 / 皮肤的「多形态立绘」替换表）。

    结构（core/config/IPetSkinPolyInfo.cs）：
      root_exists: bool
      count: int32
      repeat count times:
        id: int32          # 表内序号
        petid: int32       # 精灵多形态时的精灵 id；皮肤行为 0
        replaceid: string  # u16 长度 + utf8，多个替换立绘用 ';' 分隔
        skinid: int32      # 皮肤 id - 1400000；精灵行为 0
    立绘资源：Assets/Art/Ui/assets/pet/half/{立绘 id}.jpg
    形态 0 用 petid（皮肤用 1400000 + skinid），形态 1..N 用 replaceid 依次取。
    """
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["id"] = r.ReadSignedInt()
            temp["petid"] = r.ReadSignedInt()
            temp["replaceid"] = r.ReadUTFBytesWithLength()
            temp["skinid"] = r.ReadSignedInt()
            result["root"].append(temp)

    pos = r.f.tell()
    if pos != len(data):
        raise ValueError(f"pet_skin_poly 结构不匹配：解析到 {pos}/{len(data)} 字节")

    write_json(output_json_path, result)

def parse_and_dump_JackPotShop(input_bytes_path, output_json_path):
    """解析 JackPotShop.bytes（「星河长明商店」：精灵 / 物品 / 因子三个页签）。

    结构（core/config/JackPotShop/*.cs，共 3 层 bool 判断）：
      IRootInterface: bool 是否有 root → IRoot
      IRoot: bool 是否有 BlueChipShops → IBlueChipShops
      IBlueChipShops:
        bool + int32 count + count 条 IBulechipShopItem
        Endday(string) / Endtime(string) / Openday(string)
      IBulechipShopItem（字段顺序即 Parse 顺序）：
        Endtime(int32) ID(int32) Opentime(int32) batch(int32) commodity(u16+utf8)
        exchangeId(int32) forever(int32) petinfo(u16+utf8)
        [bool + int32 count + count*int32] productID
        productName(u16+utf8) productPrice(int32) shopkind(int32)
    shopkind：1=精灵 / 2=物品 / 5=因子；batch=限兑次数；productName 用「名称*数量」编码。
    """
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": {}}

    if r.read_bool():  # IRootInterface
        if r.read_bool():  # IRoot
            shops = {"BulechipShop": [], "Endday": "", "Endtime": "", "Openday": ""}
            if r.read_bool():  # IBlueChipShops
                n = r.ReadSignedInt()
                for _ in range(n):
                    item = {}
                    item["Endtime"] = r.ReadSignedInt()
                    item["ID"] = r.ReadSignedInt()
                    item["Opentime"] = r.ReadSignedInt()
                    item["batch"] = r.ReadSignedInt()
                    item["commodity"] = r.ReadUTFBytesWithLength()
                    item["exchangeId"] = r.ReadSignedInt()
                    item["forever"] = r.ReadSignedInt()
                    item["petinfo"] = r.ReadUTFBytesWithLength()
                    if r.read_bool():
                        cnt = r.ReadSignedInt()
                        item["productID"] = [r.ReadSignedInt() for _ in range(cnt)]
                    else:
                        item["productID"] = []
                    item["productName"] = r.ReadUTFBytesWithLength()
                    item["productPrice"] = r.ReadSignedInt()
                    item["shopkind"] = r.ReadSignedInt()
                    shops["BulechipShop"].append(item)
            shops["Endday"] = r.ReadUTFBytesWithLength()
            shops["Endtime"] = r.ReadUTFBytesWithLength()
            shops["Openday"] = r.ReadUTFBytesWithLength()
            result["root"]["BlueChipShops"] = shops

    pos = r.f.tell()
    if pos != len(data):
        raise ValueError(f"JackPotShop 结构不匹配：解析到 {pos}/{len(data)} 字节")

    write_json(output_json_path, result)


def parse_and_dump_new_se(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["AdditionNum"] = r.ReadSignedInt()
            temp["AdditionType"] = r.ReadSignedInt()
            temp["Args"] = r.ReadUTFBytesWithLength()
            temp["Des"] = r.ReadUTFBytesWithLength()
            temp["Desc"] = r.ReadUTFBytesWithLength()
            temp["Eid"] = r.ReadSignedInt()
            temp["Idx"] = r.ReadSignedInt()
            temp["Intro"] = r.ReadUTFBytesWithLength()
            temp["ItemId"] = r.ReadSignedInt()
            temp["StarLevel"] = r.ReadSignedInt()
            temp["Stat"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_new_super_design(input_bytes_path, output_json_path):
    """解析赛尔号客户端的因子关卡数据文件。"""
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    if not r.read_bool():
        write_json(output_json_path, result)
        return

    if r.read_bool():
        design_count = r.ReadSignedInt()
        for _ in range(design_count):
            design_item = {}

            if r.read_bool():
                design_item["achievement"] = {
                    "branch_id": r.ReadSignedInt(),
                    "rule_id": r.ReadSignedInt(),
                }
            else:
                design_item["achievement"] = None

            if r.read_bool():
                exchange_id = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    exchange_id = [r.ReadSignedInt() for _ in range(count)]
                exchange_product_id = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    exchange_product_id = [r.ReadSignedInt() for _ in range(count)]
                design_item["configure"] = {
                    "exchange_id": exchange_id,
                    "exchange_product_id": exchange_product_id,
                    "exchange_mintmark": r.ReadSignedInt(),
                    "fail_times": r.ReadSignedInt(),
                    "progress_value": r.ReadSignedInt(),
                    "time_value": r.ReadSignedInt(),
                    "times": r.ReadSignedInt(),
                    "needmon": r.ReadSignedInt(),
                }
            else:
                design_item["configure"] = None

            if r.read_bool():
                battle_cnt = r.ReadSignedInt()
                desc = r.ReadUTFBytesWithLength()
                out = r.ReadSignedInt()
                task = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    for _ in range(count):
                        task.append({
                            "battle_boss": r.ReadSignedInt(),
                            "battle_type": r.ReadSignedInt(),
                            "battlelevel": r.ReadSignedInt(),
                            "desc": r.ReadUTFBytesWithLength(),
                            "id": r.ReadSignedInt(),
                        })
                task_style = r.ReadSignedInt()
                design_item["easy_battle"] = {
                    "desc": desc,
                    "task": task,
                    "battle_cnt": battle_cnt,
                    "out": out,
                    "task_style": task_style,
                }
            else:
                design_item["easy_battle"] = None

            if r.read_bool():
                battle_cnt = r.ReadSignedInt()
                desc = r.ReadUTFBytesWithLength()
                out = r.ReadSignedInt()
                rule_id = r.ReadUTFBytesWithLength()
                task = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    for _ in range(count):
                        task.append({
                            "battle_boss": r.ReadSignedInt(),
                            "battle_type": r.ReadSignedInt(),
                            "battlelevel": r.ReadSignedInt(),
                            "desc": r.ReadUTFBytesWithLength(),
                            "id": r.ReadSignedInt(),
                        })
                task_style = r.ReadSignedInt()
                design_item["hard_battle"] = {
                    "desc": desc,
                    "rule_id": rule_id,
                    "task": task,
                    "battle_cnt": battle_cnt,
                    "out": out,
                    "task_style": task_style,
                }
            else:
                design_item["hard_battle"] = None

            design_item["id"] = r.ReadSignedInt()

            if r.read_bool():
                battle_cnt = r.ReadSignedInt()
                desc = r.ReadUTFBytesWithLength()
                out = r.ReadSignedInt()
                rule_id = r.ReadUTFBytesWithLength()
                task = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    for _ in range(count):
                        task.append({
                            "battle_boss": r.ReadSignedInt(),
                            "battle_type": r.ReadSignedInt(),
                            "battlelevel": r.ReadSignedInt(),
                            "desc": r.ReadUTFBytesWithLength(),
                            "id": r.ReadSignedInt(),
                        })
                task_style = r.ReadSignedInt()
                design_item["normal_battle"] = {
                    "desc": desc,
                    "rule_id": rule_id,
                    "task": task,
                    "battle_cnt": battle_cnt,
                    "out": out,
                    "task_style": task_style,
                }
            else:
                design_item["normal_battle"] = None

            if r.read_bool():
                design_item["reward"] = {
                    "gain_value": r.ReadSignedInt(),
                    "item_id": r.ReadSignedInt(),
                    "mint_mark_id": r.ReadSignedInt(),
                    "monster_id": r.ReadSignedInt(),
                }
            else:
                design_item["reward"] = None

            if r.read_bool():
                rule_list = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    for _ in range(count):
                        rule_list.append({
                            "args": r.ReadUTFBytesWithLength(),
                            "check_tips": r.ReadUTFBytesWithLength(),
                            "fail_tips": r.ReadUTFBytesWithLength(),
                            "id": r.ReadSignedInt(),
                            "mould_id": r.ReadSignedInt(),
                            "repeat_tips": r.ReadUTFBytesWithLength(),
                            "user_info": r.ReadUTFBytesWithLength(),
                        })
                design_item["rules"] = {"rule": rule_list}
            else:
                design_item["rules"] = None

            if r.read_bool():
                product_id = []
                if r.read_bool():
                    count = r.ReadSignedInt()
                    product_id = [r.ReadSignedInt() for _ in range(count)]
                design_item["sweep"] = {"product_id": product_id}
            else:
                design_item["sweep"] = None

            result["root"].append(design_item)

    write_json(output_json_path, result)

def parse_and_dump_archivesBook(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["bookid"] = r.ReadSignedInt()
            temp["chapterid"] = r.ReadSignedInt()
            temp["chaptername"] = r.ReadUTFBytesWithLength()
            temp["id"] = r.ReadSignedInt()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["txt"] = [r.ReadUTFBytesWithLength() for _ in range(a)]
            if r.read_bool():
                b = r.ReadSignedInt()
                temp["txtdivide"] = [r.ReadSignedInt() for _ in range(b)]
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_archivesStory(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["classid"] = r.ReadSignedInt()
            temp["classname"] = r.ReadUTFBytesWithLength()
            temp["id"] = r.ReadSignedInt()
            temp["isrec"] = r.ReadSignedInt()
            temp["monid"] = r.ReadSignedInt()
            temp["monname"] = r.ReadUTFBytesWithLength()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["samemonid"] = [r.ReadSignedInt() for _ in range(a)]
            temp["storyid"] = r.ReadSignedInt()
            temp["txt"] = r.ReadUTFBytesWithLength()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_move_stones(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["accuracy"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            temp["max_pp"] = r.ReadSignedInt()
            temp["move_effect"] = []
            if r.read_bool():
                a = r.ReadSignedInt()
                for _ in range(a):
                    t = {}
                    t["id"] = r.ReadSignedInt()
                    if r.read_bool():
                        b = r.ReadSignedInt()
                        t["side_effect"] = [r.ReadSignedInt() for _ in range(b)]
                    if r.read_bool():
                        c = r.ReadSignedInt()
                        t["side_effect_arg"] = [r.ReadSignedInt() for _ in range(c)]
                    temp["move_effect"].append(t)
            temp["name"] = r.ReadUTFBytesWithLength()
            temp["power"] = r.ReadSignedInt()
            temp["type"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_fragment(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["ID"] = r.ReadSignedInt()
            temp["MonsterID"] = r.ReadSignedInt()
            temp["MoveID"] = r.ReadSignedInt()
            temp["MovesConsume"] = r.ReadSignedInt()
            temp["NeedmonID"] = r.ReadSignedInt()
            temp["NewSeIdx"] = r.ReadSignedInt()
            temp["NewseConsume"] = r.ReadSignedInt()
            temp["PetConsume"] = r.ReadSignedInt()
            temp["PetLimit"] = r.ReadSignedInt()
            temp["Rarity"] = r.ReadSignedInt()
            temp["effectId"] = r.ReadSignedInt()
            temp["show"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_partner(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["bitbuf"] = r.ReadSignedInt()
            temp["choice"] = r.ReadSignedInt()
            temp["cost"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["partnerMonsterId"] = [r.ReadSignedInt() for _ in range(a)]
            temp["partnerName"] = r.ReadUTFBytesWithLength()
            temp["partnerNumber"] = r.ReadSignedInt()
            temp["type"] = r.ReadUTFBytesWithLength()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_partnerEffectUpgrade(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["descAfter"] = r.ReadUTFBytesWithLength()
            temp["descBefore"] = r.ReadUTFBytesWithLength()
            temp["id"] = r.ReadSignedInt()
            temp["monID"] = r.ReadSignedInt()
            if r.read_bool():
                a = r.ReadSignedInt()
                temp["skill"] = [r.ReadUTFBytesWithLength() for _ in range(a)]
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_battlepass_shop(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["buytype"] = r.ReadSignedInt()
            temp["commodity"] = r.ReadUTFBytesWithLength()
            temp["consumeitemid"] = r.ReadSignedInt()
            temp["discount"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            temp["limit"] = r.ReadSignedInt()
            temp["price"] = r.ReadSignedInt()
            temp["quantity"] = r.ReadSignedInt()
            temp["sort"] = r.ReadSignedInt()
            temp["userinfo"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_sp_hide_moves_shop(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["CoinId"] = r.ReadSignedInt()
            temp["ItemId"] = r.ReadSignedInt()
            temp["ItemName"] = r.ReadUTFBytesWithLength()
            temp["Limit"] = r.ReadSignedInt()
            temp["MonsterId"] = r.ReadSignedInt()
            temp["MoveId"] = r.ReadSignedInt()
            temp["Price"] = r.ReadSignedInt()
            temp["UserInfoId"] = r.ReadSignedInt()
            temp["UserInfoPos"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_exchange_clt(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["BitSetId"] = r.ReadSignedInt()
            temp["LimitCnt"] = r.ReadSignedInt()
            temp["Limittype"] = r.ReadSignedInt()
            temp["POPID"] = r.ReadSignedInt()
            temp["Subtag"] = r.ReadSignedInt()
            temp["UserInfoBitPos"] = r.ReadSignedInt()
            temp["UserInfoId"] = r.ReadSignedInt()
            temp["batch"] = r.ReadSignedInt()
            temp["boundmonster"] = r.ReadSignedInt()
            temp["coinid"] = r.ReadSignedInt()
            temp["cointype"] = r.ReadSignedInt()
            temp["count"] = r.ReadSignedInt()
            temp["id"] = r.ReadSignedInt()
            temp["isjustone"] = r.ReadSignedInt()
            temp["monappend"] = r.ReadUTFBytesWithLength()
            temp["price"] = r.ReadSignedInt()
            temp["realid"] = r.ReadSignedInt()
            temp["shopid"] = r.ReadSignedInt()
            temp["top"] = r.ReadSignedInt()
            temp["type"] = r.ReadSignedInt()
            result["root"].append(temp)

    write_json(output_json_path, result)

def parse_and_dump_Activity_TimeUpdateConfig(input_bytes_path, output_json_path):
    with open(input_bytes_path, "rb") as f:
        data = f.read()

    r = BytesReader(data)
    result = {"root": []}

    # 检查根布尔标志
    # r.read_bool()
    if not r.read_bool():
        pass
    else:
        n = r.ReadSignedInt()
        for _ in range(n):
            temp = {}
            temp["beginning"] = r.ReadUTFBytesWithLength()
            temp["ending"] = r.ReadUTFBytesWithLength()
            temp["id"] = r.ReadSignedInt()
            temp["name"] = r.ReadUTFBytesWithLength()
            temp["parameters1"] = r.ReadSignedInt()
            temp["parameters2"] = r.ReadSignedInt()
            temp["parameters3"] = r.ReadSignedInt()
            temp["parameters4"] = r.ReadSignedInt()
            temp["parametersDesc"] = r.ReadUTFBytesWithLength()
            result["root"].append(temp)

    write_json(output_json_path, result)

def xml_to_json7(xml_file_path, output_json_path=None):
    """
    将Monster XML文件转换为指定格式的JSON
    
    参数:
        xml_file_path: XML文件路径
        output_json_path: 输出JSON文件路径，若为None则在原目录生成
    """
    # 解析XML文件
    tree = ET.parse(xml_file_path)
    root = tree.getroot()
    
    # 构建目标JSON结构
    result = {
        "root": {
            "Monster": []
        }
    }
    
    # 处理每个Monster元素
    for monster in root.findall('Monster'):
        # 基础属性字典
        monster_data = {}
        
        # 处理Monster的所有属性
        for attr in monster.attrib:
            # 尝试将数值类型的属性转换为整数
            try:
                monster_data[attr] = int(monster.attrib[attr])
            except (ValueError, TypeError):
                # 无法转换为整数的保持字符串类型
                monster_data[attr] = monster.attrib[attr]
        
        # 将处理好的怪物数据添加到结果中
        result['root']['Monster'].append(monster_data)
    
    # temp = {
    #     "ID": 4543,
    #     "DefName": "九青",
    #     "Type": "圣灵 地面",
    #     "Height": 162,
    #     "Weight": 56,
    #     "Features": "2023年9月巅峰圣战精灵……“有些约定，就是一开始便知道结局，也还是会义无反顾嘛……”九青看着手中的信封，呆呆的注视着望不到边际的北方。"
    # }
    # result['root']['Monster'].append(temp)
    
    # 如果未指定输出路径，在原XML目录生成
    if not output_json_path:
        xml_dir = os.path.dirname(xml_file_path)
        xml_filename = os.path.splitext(os.path.basename(xml_file_path))[0]
        output_json_path = os.path.join(xml_dir, f"{xml_filename}.json")
    
    # 保存为JSON文件
    with open(output_json_path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False)
    
    print(f"转换完成，JSON文件已保存至: {output_json_path}")
    return result

def xml_to_json8(xml_file_path, output_json_path=None):
    """
    将Monster XML文件转换为指定格式的JSON
    
    参数:
        xml_file_path: XML文件路径
        output_json_path: 输出JSON文件路径，若为None则在原目录生成
    """
    # 解析XML文件
    tree = ET.parse(xml_file_path)
    root = tree.getroot()
    
    # 构建目标JSON结构
    result = {
        "MovesTbl": {
            "Moves": {
                "Move": []
            }
        }
    }
    
    # 处理每个Monster元素
    for monster in root.findall('item'):
        # 基础属性字典
        monster_data = {}
        
        # 处理Monster的所有属性
        for attr in monster.attrib:
            # 尝试将数值类型的属性转换为整数
            try:
                monster_data[attr] = int(monster.attrib[attr])
            except (ValueError, TypeError):
                # 无法转换为整数的保持字符串类型
                monster_data[attr] = monster.attrib[attr]
        
        # 将处理好的怪物数据添加到结果中
        result['MovesTbl']['Moves']['Move'].append(monster_data)
    
    # 如果未指定输出路径，在原XML目录生成
    if not output_json_path:
        xml_dir = os.path.dirname(xml_file_path)
        xml_filename = os.path.splitext(os.path.basename(xml_file_path))[0]
        output_json_path = os.path.join(xml_dir, f"{xml_filename}.json")
    
    # 保存为JSON文件
    with open(output_json_path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False)
    
    print(f"转换完成，JSON文件已保存至: {output_json_path}")
    return result

def xml_to_json9(xml_file_path, output_json_path=None):
    """
    将Monster XML文件转换为指定格式的JSON
    
    参数:
        xml_file_path: XML文件路径
        output_json_path: 输出JSON文件路径，若为None则在原目录生成
    """
    # 解析XML文件
    tree = ET.parse(xml_file_path)
    root = tree.getroot()
    
    # 构建目标JSON结构
    result = {
        "root": {
            "Effect": []
        }
    }
    
    # 处理每个Monster元素
    for monster in root.findall('Effect'):
        # 基础属性字典
        monster_data = {}
        
        # 处理Monster的所有属性
        for attr in monster.attrib:
            # 尝试将数值类型的属性转换为整数
            try:
                monster_data[attr] = int(monster.attrib[attr])
            except (ValueError, TypeError):
                # 无法转换为整数的保持字符串类型
                monster_data[attr] = monster.attrib[attr]
        
        # 将处理好的怪物数据添加到结果中
        result['root']['Effect'].append(monster_data)
    
    # 如果未指定输出路径，在原XML目录生成
    if not output_json_path:
        xml_dir = os.path.dirname(xml_file_path)
        xml_filename = os.path.splitext(os.path.basename(xml_file_path))[0]
        output_json_path = os.path.join(xml_dir, f"{xml_filename}.json")
    
    # 保存为JSON文件
    with open(output_json_path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False)
    
    print(f"转换完成，JSON文件已保存至: {output_json_path}")
    return result

def export_swf_to_svg(ffdec_jar_path, input_swf_path, export_type="frame"):
    root_dir_path = PLUGIN_BASE_DIR / "魂印"
    root_dir_path.mkdir(parents=True, exist_ok=True)
    if (root_dir_path / f"{input_swf_path}.svg").exists() or (root_dir_path / f"{input_swf_path}.png").exists():
        return
    # ========== 基础配置 ==========
    # 根目录（外层文件夹）
    root_dir = str(root_dir_path)
    # SWF专属目录（内层文件夹）
    swf_dir = os.path.join(root_dir, str(input_swf_path))
    # SWF文件路径
    swf_file_path = os.path.join(swf_dir, f"{input_swf_path}.swf")
    # 保存原始工作目录（修复缺失的original_cwd）
    original_cwd = os.getcwd()

    try:
        # CI 环境通常不会自带 ffdec；缺失时跳过导出，保证脚本其它数据仍能生成。
        if ffdec_jar_path and not os.path.exists(ffdec_jar_path):
            print(f"未找到 ffdec.jar：{ffdec_jar_path}，跳过魂印导出（{input_swf_path}）")
            return True

        # ========== 1. 创建目录 + 下载SWF ==========
        os.makedirs(swf_dir, exist_ok=True)

        # 下载SWF文件
        url = f'https://seer.61.com/resource/effectIcon/{input_swf_path}.swf'
        r = requests.get(url, timeout=10)  # 添加超时，避免卡死
        if r.status_code != 404:
            with open(swf_file_path, "wb") as file:
                file.write(r.content)
            print(f"✅ 成功下载SWF: {swf_file_path}")
        else:
            print(f"❌ 下载SWF失败，状态码: {r.status_code}")
            if not os.path.exists(swf_file_path):  # 本地无文件则直接返回
                return False

        # ========== 2. 切换目录 + 构建FFDec命令 ==========
        os.chdir(swf_dir)  # 切换到SWF专属目录

        # 构建基础命令
        command = ['java', '-jar', ffdec_jar_path]

        # 添加预选项（导出为SVG格式）
        if export_type == "frame":
            command.extend(['-format', 'frame:svg'])
        elif export_type == "sprite":
            try:
                command.extend(['-format', 'sprite:svg'])
            except Exception as e:
                command.extend(['-format', 'shape:svg'])

        # 添加导出指令（FFDec 18.x/24.x兼容格式）
        command.extend([
            '-export', export_type,
            swf_dir,  # 导出目录（SWF专属目录）
            f"{input_swf_path}.swf"  # SWF文件名（当前目录下）
        ])

        # ========== 3. 执行导出命令 ==========
        # 修复：延长超时时间（10秒太短），取消text=True避免编码错误
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            timeout=10,
            encoding='gbk'  # 适配Windows中文输出
        )

        # ========== 4. 核心功能：查找最后文件夹 + 复制SVG ==========
        # 步骤1：遍历SWF目录下的所有子文件夹（精灵/帧文件夹）
        sub_folders = []
        for item in os.listdir(swf_dir):
            item_path = os.path.join(swf_dir, item)
            # 只筛选文件夹，且排除隐藏文件夹
            if os.path.isdir(item_path) and not item.startswith('.'):
                sub_folders.append(item_path)

        if not sub_folders:
            print(f"❌ 未找到任何子文件夹，无法复制SVG")
            return True  # 导出成功但无子文件夹，返回True

        # 步骤2：按文件夹名称排序（字符串排序），取最后一个
        # 排序规则：按名称从A-Z、0-9，取最后面的文件夹
        sub_folders.sort(key=lambda x: os.path.basename(x))
        last_folder = sub_folders[-1]
        last_folder_name = os.path.basename(last_folder)

        # 步骤3：查找该文件夹内的所有SVG文件
        svg_files = []
        for item in os.listdir(last_folder):
            if item.lower().endswith('.svg'):  # 忽略大小写
                svg_files.append(os.path.join(last_folder, item))

        if not svg_files:
            print(f"❌ 最后文件夹{last_folder_name}内无SVG文件")
            return True

        # 步骤4：复制SVG到外层文件夹（root_dir）
        for svg_file in svg_files:
            # 目标路径：外层文件夹 + 原SVG文件名（可自定义命名）
            target_svg_path = os.path.join(
                root_dir,  # 外层文件夹
                f"{input_swf_path}.svg"
            )
            # 复制文件（覆盖已存在的文件）
            shutil.copy2(svg_file, target_svg_path)
        
        # 步骤5：把有位图的svg改成png
        try:
            # 读取SVG文件内容（指定UTF-8编码，兼容中文文件名）
            with open(target_svg_path, 'r', encoding='utf-8') as f:
                svg_content = f.read()
            
            # 正则匹配SVG中内嵌的Base64位图（支持PNG/JPG/JPEG/GIF/BMP/WebP等常见格式）
            # 匹配规则：data:image/[格式];base64,[Base64编码内容]，忽略大小写
            pattern = r'data:image/(png|jpg|jpeg|gif|bmp|webp);base64,([^"\']+)'
            matches = re.findall(pattern, svg_content, re.IGNORECASE)
            
            if not matches:
                return
            
            # 遍历所有匹配的位图（一个SVG可能内嵌多个）
            for idx, (img_format, base64_data) in enumerate(matches, 1):
                try:
                    # 解码Base64数据（处理可能的空白字符）
                    base64_data = base64_data.strip()
                    img_data = base64.b64decode(base64_data)
                    
                    # 生成保存的图片文件名（避免重复，格式：SVG名_位图序号.格式）
                    img_filename = f"{input_swf_path}.{img_format.lower()}"
                    img_save_path = os.path.join(root_dir, img_filename)
                    
                    # 保存图片
                    with open(img_save_path, 'wb') as f:
                        f.write(img_data)
                    
                    os.remove(target_svg_path)
                
                    print(f"✅ {input_swf_path}：提取第{idx}个位图 → {img_save_path}")

                except base64.binascii.Error:
                    print(f"❌ {input_swf_path} 第{idx}个位图：Base64编码格式错误，提取失败")
                except Exception as e:
                    print(f"❌ {input_swf_path} 第{idx}个位图：提取失败，错误：{str(e)[:50]}...")
        
        except UnicodeDecodeError:
            # 尝试用GBK编码读取（兼容部分非UTF-8的SVG）
            try:
                with open(target_svg_path, 'r', encoding='gbk') as f:
                    svg_content = f.read()
                # 重新匹配位图
                matches = re.findall(pattern, svg_content, re.IGNORECASE)
                if matches:
                    # 复用上面的提取逻辑（简化版）
                    for idx, (img_format, base64_data) in enumerate(matches, 1):
                        try:
                            img_data = base64.b64decode(base64_data.strip())
                            img_filename = f"{input_swf_path}.{img_format.lower()}"
                            img_save_path = os.path.join(root_dir, img_filename)
                            with open(img_save_path, 'wb') as f:
                                f.write(img_data)
                            os.remove(target_svg_path)
                            print(f"✅ {input_swf_path}（GBK编码）：提取第{idx}个位图 → {img_save_path}")
                        except:
                            print(f"❌ {input_swf_path}（GBK编码）第{idx}个位图：提取失败")
            except:
                print(f"❌ {input_swf_path}：文件编码既非UTF-8也非GBK，无法读取（跳过）")
        except PermissionError:
            print(f"❌ {input_swf_path}：无读取权限（跳过）")
        except Exception as e:
            print(f"❌ {input_swf_path}：处理失败，错误：{str(e)[:50]}...")

    except Exception as e:
        print(f"✗ 发生意外错误: {type(e).__name__} - {str(e)}")
        return False
    finally:
        # 无论是否出错，都恢复原始工作目录
        os.chdir(original_cwd)

    return True

def export_swf_to_png(ffdec_jar_path):
    items_db_path = data_path / f"items_{version1}.db"
    if not items_db_path.is_file():
        print(f"跳过道具 PNG 导出：未找到 {items_db_path}")
        return

    prop_root = PLUGIN_BASE_DIR / "道具"
    prop_root.mkdir(parents=True, exist_ok=True)
    ffdec_jar = str(ffdec_jar_path)
    if ffdec_jar and not os.path.exists(ffdec_jar):
        print(f"未找到 ffdec.jar：{ffdec_jar}，跳过道具 PNG 导出")
        return

    conn = sqlite3.connect(str(items_db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM items")
    rows = cursor.fetchall()
    columns = [desc[0] for desc in cursor.description]
    data_list = [dict(zip(columns, row)) for row in rows]

    for item in data_list:
        if item["url"] == "undefined":
            continue
        url = item["url"][21:]
        item_id = item["ID"]

        final_png_path = prop_root / url / f"{item_id}.png"
        if final_png_path.is_file():
            continue

        # ========== 路径配置（与 export_swf_to_svg 一致：PLUGIN_BASE_DIR 下）==========
        root_dir = str(prop_root)
        swf_dir = os.path.join(root_dir, str(item_id))
        swf_file = os.path.join(swf_dir, f"{item_id}.swf")
        export_dir = swf_dir
        target_dir = os.path.join(root_dir, url)
        if os.path.exists(swf_dir):
            continue
        os.makedirs(swf_dir, exist_ok=True)
        (Path(swf_dir) / ".gitkeep").touch(exist_ok=True)
        os.makedirs(target_dir, exist_ok=True)
        (Path(target_dir) / ".gitkeep").touch(exist_ok=True)

        original_cwd = os.getcwd()

        try:
            # 下载 SWF
            swf_url = f'https://seer.61.com/resource/{url}{item_id}.swf'
            r = requests.get(swf_url, timeout=5)
            if r.status_code != 404:
                with open(swf_file, "wb") as f:
                    f.write(r.content)
            else:
                print(f"❌ {item_id} SWF 文件不存在（404）")
                continue

            os.chdir(swf_dir)

            # ==============================================
            # 第一步：始终优先【原始位图】目录 bitmap；仅当其中没有任何图片时，才进入后面的 Sprite 导出与选目录逻辑。
            # ==============================================
            # FFDec CLI 的 itemtype 为 image（DefineBits 等），没有 bitmap；用错类型时目录为空，永远“检测不到”
            bitmap_output = os.path.join(export_dir, "bitmap")
            cmd_bitmap = [
                'java', '-jar', ffdec_jar,
                '-format', 'image:png',
                '-export', 'image', bitmap_output, f"{item_id}.swf"
            ]
            subprocess.run(cmd_bitmap, capture_output=True, timeout=3, encoding='gbk')

            # 查找导出的位图（默认可能为 png/jpeg；加 bmp/gif/webp 兼容未指定 -format 的旧行为）
            bitmap_found = None
            if os.path.exists(bitmap_output):
                for root, dirs, files in os.walk(bitmap_output):
                    for f in files:
                        if f.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp')):
                            bitmap_found = os.path.join(root, f)
                            break
                    if bitmap_found:
                        break

            if bitmap_found:
                final_png_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bitmap_found, final_png_path)
                print(f"✅ {item_id}：导出位图 PNG")
                continue

            # ==============================================
            # 第二步：无位图 → 导出 Sprite as PNG
            # ==============================================
            cmd_sprite = [
                'java', '-jar', ffdec_jar,
                '-format', 'sprite:png',
                '-export', 'sprite', export_dir, f"{item_id}.swf"
            ]
            subprocess.run(cmd_sprite, check=True, capture_output=True, timeout=3, encoding='gbk')

            # Sprite 导出完成后仍优先 bitmap：若此时 bitmap 下已有图（与第一步相同扩展名），则不用 DefineSprite 等目录。
            bitmap_after_sprite = None
            if os.path.isdir(bitmap_output):
                for root, dirs, files in os.walk(bitmap_output):
                    for f in files:
                        if f.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp')):
                            bitmap_after_sprite = os.path.join(root, f)
                            break
                    if bitmap_after_sprite:
                        break
            if bitmap_after_sprite:
                final_png_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bitmap_after_sprite, final_png_path)
                print(f"✅ {item_id}：导出位图 PNG")
                continue

            # Sprite 帧目录：原先 sorted 取末项会误判（如 DefineSprite_14 字典序在 DefineSprite_2 前）；
            # 且末目录可能无 PNG。bitmap 已在上方处理；此处只在其余「含 PNG」子目录里，按名称中数字段的最大值择优（_1/_3/_14 → 14；数字在中间同样参与比较）。
            def _sprite_dir_numeric_rank(dirname: str) -> int:
                nums = [int(x) for x in re.findall(r"\d+", dirname)]
                return max(nums) if nums else -1

            sprite_candidates: list[tuple[int, str, list[str]]] = []
            for d in os.listdir(export_dir):
                if d.startswith(".") or d.lower() == "bitmap":
                    continue
                sub = os.path.join(export_dir, d)
                if not os.path.isdir(sub):
                    continue
                pngs = [f for f in os.listdir(sub) if f.lower().endswith(".png")]
                if not pngs:
                    continue
                sprite_candidates.append((_sprite_dir_numeric_rank(d), d, pngs))

            if not sprite_candidates:
                continue
            sprite_candidates.sort(key=lambda t: (t[0], t[1]))
            _, pick_dir, pngs = sprite_candidates[-1]
            final_png_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(os.path.join(export_dir, pick_dir, pngs[0]), final_png_path)
            print(f"✅ {item_id}：矢量导出 PNG")

        except Exception as e:
            print(f"❌ {item_id} 失败：{str(e)}")
        finally:
            os.chdir(original_cwd)

    conn.close()

    # ---------- 座驾：cloth.type=mount → SymbolClass/帧标签 pet 的第一帧，200% PNG ----------
    export_mount_pet_from_cloth_swf(ffdec_jar_path=ffdec_jar, prop_root=prop_root/"item/cloth/icon")


def _resolve_cloth_db_path() -> Path | None:
    """优先 cloth_{version1}.db，其次 cloth.db / 最新 cloth_*.db。"""
    cands: list[Path] = []
    ver = globals().get("version1")
    if ver:
        cands.append(data_path / f"cloth_{ver}.db")
    cands.append(data_path / "cloth.db")
    cands.extend(sorted(data_path.glob("cloth_*.db"), key=lambda p: p.stat().st_mtime, reverse=True))
    seen: set[Path] = set()
    for p in cands:
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        if p.is_file():
            return p
    return None


def _find_pet_sprite_frame(xml_path: Path, symbols_csv: Path | None) -> tuple[int, int] | None:
    """
    定位要导出的 (spriteId, frame)：
    1) 任意 sprite 上 FrameLabelTag name=pet 的起始帧；
    2) 否则 SymbolClass 名为 pet 的 sprite 第 1 帧。
    """
    try:
        root = ET.parse(xml_path).getroot()
    except Exception:
        return None

    for sprite in root.iter("item"):
        if sprite.get("type") != "DefineSpriteTag" or not sprite.get("spriteId"):
            continue
        sid = int(sprite.get("spriteId"))
        subtags = sprite.find("subTags")
        if subtags is None:
            continue
        frame = 0
        for sub in subtags.findall("item"):
            tag_type = sub.get("type")
            if tag_type == "FrameLabelTag" and sub.get("name") == "pet":
                return sid, frame + 1
            if tag_type == "ShowFrameTag":
                frame += 1

    if symbols_csv is not None and symbols_csv.is_file():
        with open(symbols_csv, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or ";" not in line:
                    continue
                cid_s, name = line.split(";", 1)
                name = name.strip().strip('"')
                if name == "pet":
                    try:
                        return int(cid_s.strip()), 1
                    except ValueError:
                        return None
    return None


def export_mount_pet_from_cloth_swf(ffdec_jar_path, prop_root: Path, zoom: float = 2.0):
    """从 cloth 表 type=mount 的道具 SWF 导出 pet 精灵首帧 PNG（默认 200%）到 prop_root/{id}.png。"""
    ffdec_jar = str(ffdec_jar_path) if ffdec_jar_path else ""
    if not ffdec_jar or not os.path.exists(ffdec_jar):
        print(f"未找到 ffdec.jar：{ffdec_jar}，跳过座驾 pet 导出")
        return

    cloth_db = _resolve_cloth_db_path()
    if cloth_db is None:
        print("未找到 cloth.db，跳过座驾 pet 导出")
        return

    out_dir = Path(prop_root)
    out_dir.mkdir(parents=True, exist_ok=True)
    # SWF 仍放在 道具/{id}/{id}.swf（与前面道具导出一致）
    swf_base = PLUGIN_BASE_DIR / "道具"

    conn = sqlite3.connect(str(cloth_db))
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT item_id, name FROM cloth WHERE type=? AND item_id>0",
            ("mount",),
        )
        mounts = [(int(r[0]), r[1]) for r in cur.fetchall()]
    finally:
        conn.close()

    if not mounts:
        print(f"cloth 无 mount 记录（{cloth_db.name}），跳过座驾 pet 导出")
        return

    missing = [(iid, n) for iid, n in mounts if not (out_dir / f"{iid}.png").is_file()]
    print(f"座驾 pet 导出：缺失 {len(missing)}/{len(mounts)}（来自 {cloth_db.name}）→ {out_dir}")
    if not missing:
        return

    for item_id, name in missing:
        final_png = out_dir / f"{item_id}.png"

        swf_dir = swf_base / str(item_id)
        swf_file = swf_dir / f"{item_id}.swf"
        swf_dir.mkdir(parents=True, exist_ok=True)

        try:
            if not swf_file.is_file() or swf_file.stat().st_size < 64:
                swf_url = f"https://seer.61.com/resource/item/cloth/icon/{item_id}.swf"
                r = requests.get(swf_url, timeout=30)
                if r.status_code == 404 or len(r.content) < 64:
                    print(f"座驾 {item_id}({name}) SWF 不存在，跳过")
                    continue
                swf_file.write_bytes(r.content)

            work = Path(tempfile.mkdtemp(prefix=f"mount_pet_{item_id}_"))
            try:
                xml_path = work / f"{item_id}.xml"
                sym_dir = work / "symbol"
                export_tmp = work / "out"
                sym_dir.mkdir(parents=True, exist_ok=True)
                export_tmp.mkdir(parents=True, exist_ok=True)

                subprocess.run(
                    [
                        "java", "-jar", ffdec_jar,
                        "-swf2xml", str(swf_file), str(xml_path),
                    ],
                    check=False,
                    capture_output=True,
                    timeout=180,
                )
                if not xml_path.is_file():
                    print(f"座驾 {item_id} swf2xml 失败，跳过")
                    continue

                subprocess.run(
                    [
                        "java", "-jar", ffdec_jar,
                        "-onerror", "ignore",
                        "-export", "symbolClass",
                        str(sym_dir),
                        str(swf_file),
                    ],
                    check=False,
                    capture_output=True,
                    timeout=120,
                )
                target = _find_pet_sprite_frame(xml_path, sym_dir / "symbols.csv")
                if target is None:
                    print(f"座驾 {item_id}({name}) 未找到 pet，跳过")
                    continue
                sprite_id, frame_no = target

                subprocess.run(
                    [
                        "java", "-jar", ffdec_jar,
                        "-onerror", "ignore",
                        "-zoom", str(zoom),
                        "-selectid", str(sprite_id),
                        "-select", f"{sprite_id}:{frame_no}",
                        "-format", "sprite:png",
                        "-export", "sprite",
                        str(export_tmp),
                        str(swf_file),
                    ],
                    check=False,
                    capture_output=True,
                    timeout=180,
                )
                pngs = sorted(export_tmp.rglob("*.png"))
                if not pngs:
                    print(f"座驾 {item_id}({name}) pet 帧导出为空，跳过")
                    continue
                shutil.copy2(pngs[0], final_png)
                print(f"座驾 pet 导出成功：{final_png.name} (sprite={sprite_id} frame={frame_no})")
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except Exception as e:
            print(f"座驾 {item_id} pet 导出失败：{type(e).__name__} - {e}")


def trim_transparent_png(src_png, dst_png):
    """按 alpha 通道把 PNG 四边裁到第一个非透明像素（alpha > 0）后另存为 dst_png。

    返回 (裁剪前尺寸, 裁剪后尺寸)；整张全透明时返回 None，不写 dst_png。
    """
    with Image.open(src_png) as im:
        rgba = im.convert("RGBA")
        bbox = rgba.getchannel("A").getbbox()
        if bbox is None:
            return None
        trimmed = rgba.crop(bbox)
        trimmed.save(dst_png, format="PNG")
        return rgba.size, trimmed.size


def export_typef_from_ui_swf(type_ids, dest_dir, ffdec_jar_path, zoom=10):
    """从 UI.swf 的 Icon_PetType_{id} 按钮导出属性大图到 dest_dir/{id}.png（默认 1000% = zoom 10）。"""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    missing = []
    for tid in type_ids:
        try:
            tid_int = int(tid)
        except (TypeError, ValueError):
            continue
        if not (dest_dir / f"{tid_int}.png").is_file():
            missing.append(tid_int)
    if not missing:
        return

    ffdec_jar = str(ffdec_jar_path) if ffdec_jar_path else ""
    if not ffdec_jar or not os.path.exists(ffdec_jar):
        print(f"未找到 ffdec.jar：{ffdec_jar}，跳过 typef（UI.swf）导出")
        return

    work_root = Path(tempfile.mkdtemp(prefix="ui_pettype_"))
    swf_path = work_root / "UI.swf"
    symbol_dir = work_root / "symbol"
    export_dir = work_root / "buttons"
    symbol_dir.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)

    try:
        print(f"下载 UI.swf 以导出 {len(missing)} 个缺失 typef ...")
        # 61.com CDN 对无参 URL 会缓存数月旧版 UI.swf，必须带时间戳参数穿透缓存
        r = requests.get("https://seer.61.com/dll/UI.swf", params={"t": int(time.time())}, timeout=120)
        r.raise_for_status()
        swf_path.write_bytes(r.content)

        subprocess.run(
            [
                "java", "-jar", ffdec_jar,
                "-onerror", "ignore",
                "-export", "symbolClass",
                str(symbol_dir),
                str(swf_path),
            ],
            check=False,
            capture_output=True,
            timeout=180,
        )
        symbols_csv = symbol_dir / "symbols.csv"
        if not symbols_csv.is_file():
            print("UI.swf symbolClass 导出失败，跳过 typef")
            return

        # symbols.csv: characterId;"Icon_PetType_12"
        tid_to_cid = {}
        with open(symbols_csv, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or ";" not in line:
                    continue
                cid_s, name = line.split(";", 1)
                name = name.strip().strip('"')
                if not name.startswith("Icon_PetType_"):
                    continue
                suffix = name[len("Icon_PetType_") :]
                if suffix.isdigit():
                    tid_to_cid[int(suffix)] = int(cid_s.strip())

        select_ids = []
        for tid in missing:
            cid = tid_to_cid.get(tid)
            if cid is None:
                print(f"UI.swf 无 Icon_PetType_{tid}，跳过 typef/{tid}.png")
                continue
            select_ids.append(cid)
        if not select_ids:
            return

        # 一次批量导出缺失按钮（zoom=10 ≈ 1000%）
        cmd = [
            "java", "-jar", ffdec_jar,
            "-onerror", "ignore",
            "-zoom", str(zoom),
            "-selectid", ",".join(str(c) for c in select_ids),
            "-format", "button:png",
            "-export", "button",
            str(export_dir),
            str(swf_path),
        ]
        subprocess.run(cmd, check=False, capture_output=True, timeout=600)

        # 目录名形如 DefineButton2_1795_Icon_PetType_1_Icon_PetType_1/1_up.png
        saved = 0
        for folder in export_dir.iterdir():
            if not folder.is_dir():
                continue
            m = re.search(r"Icon_PetType_(\d+)", folder.name)
            if not m:
                continue
            tid = int(m.group(1))
            if tid not in missing:
                continue
            up_png = folder / "1_up.png"
            if not up_png.is_file():
                pngs = sorted(folder.glob("*.png"))
                if not pngs:
                    continue
                up_png = pngs[0]
            target = dest_dir / f"{tid}.png"
            trimmed = trim_transparent_png(up_png, target)
            if trimmed is None:
                print(f"typef 导出图全透明，跳过：{target.name}")
                continue
            saved += 1
            old_size, new_size = trimmed
            print(f"typef 导出成功：{target.name} ({old_size[0]}x{old_size[1]} -> {new_size[0]}x{new_size[1]})")
        print(f"typef 从 UI.swf 导出完成：{saved}/{len(missing)}")
    except Exception as e:
        print(f"typef(UI.swf) 导出失败：{type(e).__name__} - {e}")
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def parse_configs_from_official_bytes(version: str) -> None:
    """从官方 CDN 拉 ConfigPackage bytes，用本地 parse_and_dump_* 写出 JSON。

    必须全部 parse 成功才把 JSON 提交到 data_path；任一失败则抛错且不覆盖正式目录，
    后续 DB 生成也不会继续（由 main 直接中止）。
    """
    global version1, data_path, EXPORT_DIR
    version1 = version  # parse_and_dump_item 内会读全局 version1 再下子表

    ensure_dir(str(data_path))
    ensure_dir(EXPORT_DIR)
    ensure_dir(BUNDLE_DIR)

    # petbook/addmoves 走 Flash；itemsTip 由 parse_and_dump_item 顺带产出
    skip = {"petbook", "addmoves", "itemsTip"}
    targets = [n for n in TARGET_TEXTASSET_NAMES if n not in skip]
    # itemsTip.bytes 由 parse_and_dump_item 末尾读取，需一并导出
    export_names = list(targets) + ["itemsTip"]

    _log(f"[fallback-bytes] 下载 ConfigPackage manifest version={version}")
    manifest_bytes = get_remote_manifest_bytes(version)
    manifest = parse_package_manifest(manifest_bytes)
    bundle_ids = resolve_bundles_for_targets(manifest, export_names)
    _log(f"[fallback-bytes] 需下载 bundle 数: {len(bundle_ids)}")
    for bid in sorted(bundle_ids):
        b = manifest["BundleList"][bid]
        _log(f"[fallback-bytes] 下载 {b['BundleName']}")
        data = download_bundle(b["FileHash"])
        save_bundle(data, b["BundleName"])
    export_selected_textassets(export_names)

    # (TextAsset 名, parse 函数, 输出 json 文件名)
    # moves 下游读的是 moves_unity.json
    jobs: list[tuple[str, Any, str]] = [
        ("awakendetail", parse_and_dump_awakendetail, "awakendetail.json"),
        ("monsters", parse_and_dump_monsters, "monsters.json"),
        ("mintmark", parse_and_dump_mintmark, "mintmark.json"),
        ("petEffectIcon", parse_and_dump_pet_effect_icon, "petEffectIcon.json"),
        ("effectIcon", parse_and_dump_effect_icon, "effectIcon.json"),
        ("effectag", parse_and_dump_effect_tag, "effectag.json"),
        ("effectbuff", parse_and_dump_effect_buff, "effectbuff.json"),
        ("effectDes", parse_and_dump_effect_des, "effectDes.json"),
        ("moves", parse_and_dump_moves, "moves_unity.json"),
        ("effectInfo", parse_and_dump_effect_info, "effectInfo.json"),
        ("skill_effect", parse_and_dump_skill_effect, "skill_effect.json"),
        ("skillTypes", parse_and_dump_skilltypes, "skillTypes.json"),
        ("sp_hide_moves", parse_and_dump_sp_hide_moves, "sp_hide_moves.json"),
        ("pet_skin", parse_and_dump_pet_skin, "pet_skin.json"),
        ("gems", parse_and_dump_gem, "gems.json"),
        ("pet_advance", parse_and_dump_pet_advance, "pet_advance.json"),
        ("achievements", parse_and_dump_achievements, "achievements.json"),
        ("suit", parse_and_dump_suit, "suit.json"),
        ("equip", parse_and_dump_equip, "equip.json"),
        ("buff", parse_and_dump_buff, "buff.json"),
        ("signIcon_fight", parse_and_dump_signIcon_fight, "signIcon_fight.json"),
        ("battle_effects", parse_and_dump_battle_effects, "battle_effects.json"),
        ("pet_skin_rewardtype", parse_and_dump_pet_skin_rewardtype, "pet_skin_rewardtype.json"),
        ("pet_skin_poly", parse_and_dump_pet_skin_poly, "pet_skin_poly.json"),
        ("JackPotShop", parse_and_dump_JackPotShop, "JackPotShop.json"),
        ("new_se", parse_and_dump_new_se, "new_se.json"),
        ("new_super_design", parse_and_dump_new_super_design, "new_super_design.json"),
        ("archivesBook", parse_and_dump_archivesBook, "archivesBook.json"),
        ("archivesStory", parse_and_dump_archivesStory, "archivesStory.json"),
        ("move_stones", parse_and_dump_move_stones, "move_stones.json"),
        ("Fragment", parse_and_dump_fragment, "Fragment.json"),
        ("partner", parse_and_dump_partner, "partner.json"),
        ("partnerEffectUpgrade", parse_and_dump_partnerEffectUpgrade, "partnerEffectUpgrade.json"),
        ("battlepass_shop", parse_and_dump_battlepass_shop, "battlepass_shop.json"),
        ("sp_hide_moves_shop", parse_and_dump_sp_hide_moves_shop, "sp_hide_moves_shop.json"),
        ("exchange_clt", parse_and_dump_exchange_clt, "exchange_clt.json"),
        ("Activity_TimeUpdateConfig", parse_and_dump_Activity_TimeUpdateConfig, "Activity_TimeUpdateConfig.json"),
        ("pvp_ban", parse_and_dump_pvp_ban, "pvp_ban.json"),
        ("pvp_ban_expert", parse_and_dump_pvp_ban_expert, "pvp_ban_expert.json"),
        ("pvpCostMode_cost", parse_and_dump_pvp_cost_mode_cost, "pvpCostMode_cost.json"),
        # 含 itemsOptimizeCatItems* + itemsTip
        ("itemsOptimizeCat", parse_and_dump_item, "itemsOptimizeCat.json"),
    ]

    staging = data_path / f".fallback_staging_{version}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)

    # parse_and_dump_item 从 data_path 读 *.bytes；先把导出的 bytes 拷进 staging
    for bp in Path(EXPORT_DIR).glob("*.bytes"):
        shutil.copy2(bp, staging / bp.name)

    errors: list[str] = []
    real_data_path = data_path
    real_export_dir = EXPORT_DIR
    # parse 输出、item 子表 bytes/json 都进 staging；全部成功后再提交
    data_path = staging
    EXPORT_DIR = str(staging)
    try:
        for asset, fn, out_name in jobs:
            bytes_path = staging / f"{asset}.bytes"
            out_path = staging / out_name
            if not bytes_path.is_file():
                errors.append(f"缺少 {bytes_path.name}")
                continue
            try:
                _log(f"[fallback-bytes] 解析 {asset} -> {out_name}")
                fn(bytes_path, out_path)
                if not out_path.is_file():
                    errors.append(f"{asset}: 未生成 {out_name}")
            except Exception as e:
                errors.append(f"{asset}: {type(e).__name__}: {e}")

        # itemsOptimizeCat 成功时还应产出 itemsTip.json
        if not errors and not (staging / "itemsTip.json").is_file():
            errors.append("itemsOptimizeCat: 未生成 itemsTip.json")

        if errors:
            raise RuntimeError(
                "bytes 兜底未全部解析成功（不会提交 JSON / 不会继续写 DB）:\n  - "
                + "\n  - ".join(errors)
            )

        # 全部成功：只提交 JSON 到正式 data_path
        committed = 0
        for src in staging.glob("*.json"):
            dst = real_data_path / src.name
            shutil.copy2(src, dst)
            committed += 1
        _log(
            f"[fallback-bytes] 全部 {len(jobs)} 项 parse 成功，"
            f"已提交 {committed} 个 JSON，可继续生成 DB"
        )
    finally:
        data_path = real_data_path
        EXPORT_DIR = real_export_dir
        shutil.rmtree(staging, ignore_errors=True)


def load_unity_config_jsons() -> str:
    """优先拉 Windows unity-json；不可用时用官方 CDN bytes + 本地 parse 兜底。

    兜底必须全部 parse 成功才返回；否则抛错，后续 DB 不会生成。

    环境变量：
    - UNITY_JSON_BYTES_FALLBACK=1（默认）启用兜底；=0 关闭
    - UNITY_JSON_WAIT_SEC：等服务器对齐秒数（启用兜底时默认 90，否则 600；
      设为 0 则跳过服务器、直接用 CDN bytes）
    """
    cdn_ver = get_remote_version()
    fallback = os.environ.get("UNITY_JSON_BYTES_FALLBACK", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    default_wait = "90" if fallback else "600"
    wait_sec = int(os.environ.get("UNITY_JSON_WAIT_SEC", default_wait))

    server_err: Exception | None = None
    if wait_sec <= 0:
        _log("[boot] 跳过 unity-json（等待 0s），直接使用官方 CDN bytes")
    else:
        try:
            _log(f"[boot] 尝试 unity-json（最多等待 {wait_sec}s）")
            ver = resolve_unity_version1(max_wait_sec=wait_sec)
            ver = fetch_all_target_unity_jsons_guarded(ver)
            _log(f"[boot] unity-json 成功 version1={ver}")
            return ver
        except Exception as e:
            server_err = e
            _log(f"[boot] unity-json 失败: {e}")

    if not fallback:
        if server_err is None:
            raise RuntimeError("UNITY_JSON_WAIT_SEC=0 且未启用 bytes 兜底，没有任何数据来源")
        raise server_err

    _log(f"[boot] 启用 bytes 兜底，CDN version1={cdn_ver}")
    parse_configs_from_official_bytes(cdn_ver)
    _log(f"[boot] bytes 兜底成功 version1={cdn_ver}")
    return cdn_ver


# 更新

ensure_dir(LOCAL_BASE)
_log("[boot] main.py 开始加载 Unity 配置（CI 请用 python -u）")
version1 = load_unity_config_jsons()
_log(f"[boot] Unity 配置就绪 version1={version1}")

ensure_dir(IMG_LOCAL_BASE)
version2 = img_get_remote_version()

platforms: list[tuple[str, Platform]] = [("flash", Flash(FLASH_DIR))]
for name, platform in platforms:
    version3 = platform.get_remote_version()
    platform.check_update()
    print(f"{platform.work_dir} 更新中...")
    platform.get_configs()
    platform.save_remote_version()
    time_str = datetime.now(timezone("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%SUTC%z")

manifest_bytes = img_get_remote_manifest_bytes(version2)
manifest = parse_package_manifest(manifest_bytes)
# 指定前缀列表
prefixes = ["art_ui_common"]
bundle_ids = [
    idx for idx, b in enumerate(manifest["BundleList"])
    if any(b["BundleName"].startswith(prefix) for prefix in prefixes)
]
print(f"需要下载的 bundle 数量: {len(bundle_ids)}")
for bid in bundle_ids:
    b = manifest["BundleList"][bid]
    print(f"- 下载 {b['BundleName']} ({b['FileHash']})")
    data = img_download_bundle(b["FileHash"])
    img_save_bundle(data, b["BundleName"])
export_all_png_filter(Path(os.path.join(LOCAL_BASE, "标签")))


# """神谕/觉醒"""
with open((data_path / "awakendetail.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
root = data["root"]
Task = root["Task"]


"""精灵"""
xml_path = str(FLASH_DIR / "config.xml.PetBookXMLInfo.xml")
json_path = (data_path / "petbook.json")
xml_to_json7(xml_path, json_path)
with open((data_path / "monsters.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
Monsters = data["Monsters"]
Monster = Monsters["Monster"]


"""刻印"""
with open((data_path / "mintmark.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
MintMarks = data["MintMarks"]
MintMark = MintMarks["MintMark"]
MintmarkClass = MintMarks["MintMarkClass"]
Cid = []
Cname = []
Mid = []
Mname = []
Mdes = []
Mclass = []
Mvalue = []
for i in MintmarkClass:
    Cid.append(i["ID"])
    Cname.append(i["ClassName"][:-2])
for i in MintMark:
    Mid.append(str(i["ID"]))
    Mname.append(i["Des"])
    Mdes.append(i["Des"])
    try:
        Mclass.append(Cname[Cid.index(i["MintmarkClass"])])
    except:
        Mclass.append("专属刻印")
    try:
        if len(i["Arg"]) == 6:
            A,B,C,D,E,F = i["Arg"]
    except:
        try:
            A,B,C,D,E,F = i["MaxAttriValue"]
        except:
            A,B,C,D,E,F = [0,0,0,0,0,0]
        try:
            a,b,c,d,e,f = i["ExtraAttriValue"]
            A += a
            B += b
            C += c
            D += d
            E += e
            F += f
        except:
            pass
    Mvalue.append([str(A),str(B),str(C),str(D),str(E),str(F)])
    if '·' in i["Des"]:
        try:
            Mclass.append(Cname[Cid.index(i["MintmarkClass"])])
        except:
            Mclass.append("专属刻印")
        Mid.append(str(i["ID"]))
        Mname.append(i["Des"])
        Mdes.append(i["Des"].replace('·',''))
        Mvalue.append([str(A),str(B),str(C),str(D),str(E),str(F)])
    if '-' in i["Des"]:
        try:
            Mclass.append(Cname[Cid.index(i["MintmarkClass"])])
        except:
            Mclass.append("专属刻印")
        Mid.append(str(i["ID"]))
        Mname.append(i["Des"])
        Mdes.append(i["Des"].replace('-',''))
        Mvalue.append([str(A),str(B),str(C),str(D),str(E),str(F)])
    if i["Des"] != i["Des"].lower():
        try:
            Mclass.append(Cname[Cid.index(i["MintmarkClass"])])
        except:
            Mclass.append("专属刻印")
        Mid.append(str(i["ID"]))
        Mname.append(i["Des"])
        Mdes.append(i["Des"].lower())
        Mvalue.append([str(A),str(B),str(C),str(D),str(E),str(F)])
    if '-' in i["Des"] and i["Des"] != i["Des"].lower():
        try:
            Mclass.append(Cname[Cid.index(i["MintmarkClass"])])
        except:
            Mclass.append("专属刻印")
        Mid.append(str(i["ID"]))
        Mname.append(i["Des"])
        Mdes.append(i["Des"].replace('-','').lower())
        Mvalue.append([str(A),str(B),str(C),str(D),str(E),str(F)])


"""魂印"""
with open((data_path / "effectIcon.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
root = data["root"]
effect = root["effect"]
for i in effect:    # 导出魂印图标
    export_swf_to_svg(
        ffdec_jar_path=FFDEC_JAR_PATH,
        input_swf_path=i["icon_id"],  # SWF文件名（数字）
        export_type="sprite"  # 导出精灵（frame=导出帧，sprite=导出精灵）
    )
"""魂印buff"""
with open((data_path / "effectbuff.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
root = data["root"]
Buff = root["Buff"]
"""魂印标注"""
with open((data_path / "effectDes.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
root = data["root"]
editem = root["item"]

e = []
eid = []
edesc = []
for i in effect:
    try:
        e.append([i["pet_id"][0],i["tips"]])
    except:
        pass
for i in e:
    eid.append(i[0])
    edesc.append(i[1])
buff = []
buff1 = []
buff2 = []
buff3 = []
for i in Buff:
    try:
        buff.append([i["Name"],i["Desc"],0])
    except:
        pass
for i in editem:
    try:
        buff.append([i["kinddes"],i["desc"],i["monster"]])
    except:
        buff.append([i["kinddes"],i["desc"],0])
for i in buff:
    buff1.append(i[0])
    buff2.append(i[1])
    buff3.append(i[2])


"""技能效果"""
with open((data_path / "moves_unity.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
MovesTbl = data["root"]
Moves = MovesTbl["moves"]
Moveu = Moves["move"]
xml_path = str(FLASH_DIR / "config.xml.SkillXMLInfo.xml")
json_path = (data_path / "moves.json")
xml_to_json8(xml_path, json_path)
with open((data_path / "moves.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
MovesTbl = data["MovesTbl"]
Moves = MovesTbl["Moves"]
Move = Moves["Move"]


"""技能代码"""
with open((data_path / "effectInfo.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
root = data["root"]
ParamType = root["param_type"]
Effect = root["effect"]
temp = {"id": 21, "args_num": 3, "info": "作用{0}回合，每回合反弹对手1/{2}的伤害"}
Effect.append(temp)
temp = {"id": 31, "args_num": 2, "info": "1回合做{0}次攻击"}
Effect.append(temp)
temp = {"id": 41, "args_num": 2, "info": "{0}回合本方受到的火系攻击伤害减半"}
Effect.append(temp)
temp = {"id": 42, "args_num": 2, "info": "{0}回合自己使用电招式伤害×2"}
Effect.append(temp)
temp = {"id": 174, "args_num": 5, "info": "{0}回合内，若对手使用属性攻击则{3}%自身{1}等级+{4}"}
Effect.append(temp)
xml_path = str(FLASH_DIR / "prexml/effectInfo.xml")
json_path = (data_path / "effectInfo_f.json")
xml_to_json9(xml_path, json_path)


"""属性"""
with open((data_path / "skillTypes.json"), 'r', encoding='utf-8') as f:
    data = flex_load(f)
stitem = data["root"]


"""其他（Unity JSON 已由 fetch_all_target_unity_jsons 落盘）"""
# 属性：typef 自大图按钮 Icon_PetType_{id}（UI.swf，1000%）；type 从小图标 CDN
typef_path = Path(os.path.join(LOCAL_BASE, "typef"))
type_path = Path(os.path.join(LOCAL_BASE, "type"))
typef_path.mkdir(parents=True, exist_ok=True)
type_path.mkdir(parents=True, exist_ok=True)
export_typef_from_ui_swf(
    type_ids=[i["id"] for i in stitem],
    dest_dir=typef_path,
    ffdec_jar_path=FFDEC_JAR_PATH,
    zoom=10,
)
for i in stitem:
    msg = str(i["id"]) + ".png"
    if not os.path.exists(type_path / msg):
        url = 'https://newseer.61.com/web/PetType/' + msg
        r = requests.get(url)
        if r.status_code != 404:
            with open(type_path / msg, "wb") as file:
                file.write(r.content)
            print(f"下载属性成功：{msg}")
        else:
            url = f"https://cnb.cool/SeerAPI/seer-unity-assets/-/git/raw/main/newseer/assets/art/ui/assets/pettype/{msg}?download=true"
            r = requests.get(url)
            if r.status_code != 404:
                with open(type_path / msg, "wb") as file:
                    file.write(r.content)
                print(f"下载属性成功：{msg}")


class Skill:
    """技能类，模仿原代码中的Skill类"""
    def __init__(self, id, tag, name, cat, acc, pp):
        self.id = id
        self.tag = tag
        self.name = name
        self.cat = cat
        self.acc = acc
        self.pp = pp
        self.type = 0
        self.power = 0
        self.cri = 1
        self.pri = 0
        self.id_list = []
        self.args_list = []
        self.n = 0
        self.txt = []

def generate_skill_effects():
    """生成技能效果文本的主函数"""
    # 加载moves.json数据
    moves_file = data_path / "moves.json"
    moves_file2 = data_path / "moves_unity.json"

    if not moves_file.exists():
        print(f"错误：找不到moves.json文件：{moves_file}")
        return

    with open(moves_file, 'r', encoding='utf-8') as f:
        moves_data = flex_load(f)

    with open(moves_file2, 'r', encoding='utf-8') as f:
        moves_data2 = flex_load(f)

    moves = moves_data["MovesTbl"]["Moves"]["Move"]
    movesu = moves_data2["root"]["moves"]["move"]
    temp = [
        {
            "id": 36798,
            "name": "生尘眷盼",
            "category": 2,
            "type": 100,
            "power": 90,
            "max_pp": 10,
            "accuracy": 99,
            "priority": 3,
            "side_effect": [1897, 842],
            "side_effect_arg": [2, 250, 2, 100, 50],
        },
        {
            "id": 36799,
            "name": "永世相约",
            "category": 2,
            "type": 100,
            "power": 9,
            "max_pp": 9,
            "accuracy": 99,
            "side_effect": [1454],
            "side_effect_arg": [7, 25, 5, 20],
        },
        {
            "id": 28411,
            "name": "如日方升",
            "category": 4,
            "type": 8,
            "power": 0,
            "max_pp": 5,
            "accuracy": 100,
            "must_hit": 1,
            "side_effect": [191, 2060, 854, 843],
            "side_effect_arg": [4, 3, 100, 7, 3, 100, 2, 2],
        },
        {
            "id": 36800,
            "name": "圣钧无双陨",
            "category": 1,
            "type": 100,
            "power": 140,
            "max_pp": 5,
            "accuracy": 100,
            "must_hit": 1,
            "side_effect": [426, 2061],
            "side_effect_arg": [2, 100, 2],
        },
        {
            "id": 28412,
            "name": "遂心快意",
            "category": 4,
            "type": 8,
            "power": 0,
            "max_pp": 5,
            "accuracy": 100,
            "must_hit": 1,
            "side_effect": [521, 1020, 597, 693],
            "side_effect_arg": [1, 4, 3, 2, 100],
        },
        {
            "id": 36801,
            "name": "苍灵衔乐",
            "category": 2,
            "type": 100,
            "power": 150,
            "max_pp": 5,
            "accuracy": 99,
            "side_effect": [699, 1568, 852],
            "side_effect_arg": [30, 3],
        },
        {
            "id": 36802,
            "name": "清璨星辰落",
            "category": 1,
            "type": 100,
            "power": 160,
            "max_pp": 5,
            "accuracy": 100,
            "must_hit": 1,
            "side_effect": [1843, 933, 1827, 853],
            "side_effect_arg": [300, 100, 9, 1, 1, 25, 10, 45],
        }
    ]
    for i in temp:
        movesu.append(i)

    moves_by_id = {}
    for _m in moves:
        _mid = _m.get("id")
        if _mid is not None:
            moves_by_id[_mid] = _m

    print(f"开始处理 {len(movesu)} 个技能...")

    # 为每个技能生成效果文本
    for move in movesu:
        try:
            move_id = move["id"]

            # 创建Skill对象，只设置确实存在的属性
            skill = Skill(
                id=move_id,
                tag=[''],  # 默认空标签
                name=move.get("name", f""),
                cat=move.get("category", 0),
                acc=100,  # 临时默认值，后续会覆盖
                pp=10     # 临时默认值，后续会覆盖
            )

            # 只设置确实存在的属性，不设置任何默认值
            if "accuracy" in move:
                skill.acc = move["accuracy"]
            if "max_pp" in move:
                skill.pp = move["max_pp"]

            # 只在非属性攻击技能且属性存在时设置
            if skill.cat != 4:  # 非属性攻击技能
                skill.type = move.get("type", 0)
                skill.power = move.get("power", 0)
                skill.cri = move.get("crit_rate", 1)
                _m = moves_by_id.get(move_id)
                if _m is not None:
                    skill.cri = _m["CritRate"] if "CritRate" in _m else 1
                move["crit_rate"] = skill.cri

            # 只在MustHit存在时设置必中
            if "must_hit" in move and move["must_hit"] == 1:
                skill.acc = "必中"

            # 只在Priority存在时设置优先级
            if "priority" in move:
                skill.pri = move["priority"]
                if isinstance(skill.pri, str):
                    skill.pri = int(skill.pri) if skill.pri else 0

            if len(move["side_effect"]) != 0:
                skill.id_list = [str(n) for n in move["side_effect"]]
            if len(move["side_effect_arg"]) != 0:
                skill.args_list = [str(n) for n in move["side_effect_arg"]]

            # 只在AtkNum存在时设置攻击目标数
            if "atk_num" in move:
                skill.n = move["atk_num"]

            # 隐藏效果
            _m = moves_by_id.get(move_id)
            if _m is not None:
                for m in (_m,):
                    if "CritAtkFirst" in m:
                        move["hide"] = 'CritAtkFirst'
                    if "CritAtkSecond" in m:
                        move["hide"] = 'CritAtkSecond'
                    if "CritSelfHalfHp" in m:
                        move["hide"] = 'CritSelfHalfHp'
                    if "CritFoeHalfHp" in m:
                        move["hide"] = 'CritFoeHalfHp'
                    if "DmgBindLv" in m:
                        move["hide"] = 'DmgBindLv'
                    if "DmgBindHpDv" in m:
                        move["hide"] = 'DmgBindHpDv'
                    if "PwrBindDv" in m:
                        move["hide"] = f'PwrBindDv{m["PwrBindDv"]}'
                    if "PwrDouble" in m:
                        move["hide"] = 'PwrDouble'
                    break

            # 生成效果文本
            generate_skill_text(skill)

            # 将效果文本添加到move数据中
            move["EffectText"] = skill.txt

            # 打印进度
            if move_id % 1000 == 0:
                print(f"已处理 {move_id} 个技能...")

        except Exception as e:
            print(f"处理技能 {move.get('id', '未知')} 时出错: {e}")
            continue

    print("技能效果生成完成，正在保存...")

    # 保存更新后的moves.json
    with open(data_path / "moves_done.json", 'w', encoding='utf-8') as f:
        json.dump(moves_data2, f, ensure_ascii=False)

    print(f"保存完成！共处理了 {len(moves)} 个技能。")

def generate_skill_text(skill):
    """生成技能效果文本（模仿原代码逻辑）"""
    tl = []

    # 处理优先级
    if skill.pri > 0:
        if skill.acc == '必中':
            tl.append(f'先制+{skill.pri}; 必中;')
        else:
            tl.append(f'先制+{skill.pri};')
    elif skill.pri < 0:
        if skill.acc == '必中':
            tl.append(f'先制{skill.pri}; 必中;')
        else:
            tl.append(f'先制{skill.pri};')
    else:
        if skill.acc == '必中':
            tl.append("必中;")

    # 处理攻击目标数量
    if len(skill.id_list) == 0:
        if skill.n == 0:
            if skill.cat == 1:
                tl.append('造成物理攻击伤害')
            else:
                tl.append('造成特殊攻击伤害')
        else:
            tl.append(f'组队时可以影响{skill.n}个目标')
    else:
        # 处理技能效果
        for effect_id in skill.id_list:
            for effect in Effect:
                if effect_id == str(effect["id"]):
                    try:
                        effect_text = generate_effect_text(skill, effect)
                        if effect_text:
                            # 把这里的effect_text[0]里的[color=#xxxxxx]等标签去掉
                            effect_text[0] = re.sub(r'\[color=#[0-9a-fA-F]+\]', '', effect_text[0])
                            effect_text[0] = re.sub(r'\[/color\]', '', effect_text[0])
                            effect_text[0] = re.sub(r'\[b\]', '', effect_text[0])
                            effect_text[0] = re.sub(r'\[/b\]', '', effect_text[0])
                            effect_text[0] = re.sub(r'\[indent=\d+\]', '', effect_text[0])
                            effect_text[0] = re.sub(r'\[sprite=\d+\]', '', effect_text[0])
                            effect_text[0] = re.sub(r'\[/sprite\]', '', effect_text[0])
                            tl.append(effect_text)
                    except Exception as e:
                        print(f"处理技能ID {skill.id} 效果ID {effect_id} 时出错: {e}")
                    break

    skill.txt = tl

def generate_effect_text(skill, effect):
    """生成单个效果的文本"""
    effect_id = effect["id"]
    args_num = effect.get("args_num", 0)
    info = effect.get("info", "")
    param = effect.get("param", [])

    if args_num == 0:
        return [info.rstrip(), f'{effect_id}']

    # 特殊处理某些效果ID
    elif effect_id in [21, 31, 41, 42]:
        temp = []
        for i in range(args_num):
            temp.append(skill.args_list.pop(0))
        if temp[0] == temp[1]:
            return [info.format(*temp).rstrip(), f'{effect_id}']
        else:
            temp[0] = temp[0] + '~' + temp[1]
            return [info.format(*temp).rstrip(), f'{effect_id}']

    elif effect_id in [174]:
        temp = []
        for i in range(args_num):
            temp.append(skill.args_list.pop(0))
        v_ = ["攻击", "防御", "特攻", "特防", "速度", "命中"]
        if temp[2] == '-1':
            temp[1] = v_[int(temp[1])]
        else:
            temp[1] = f"{v_[int(temp[1])]}和{v_[int(temp[2])]}"
        return [info.format(*temp).rstrip(), f'{effect_id}']

    # elif effect_id in [451]:
    #     temp = [skill.args_list[0], '1']
    #     return [info.format(*temp).rstrip(), f'{effect_id}']

    else:
        try:
            param_list = [param[i:i+3] for i in range(0, len(param), 3)]
            temp = []
            for i in range(args_num):
                temp.append(skill.args_list.pop(0))

            for p in param_list:
                for pt in ParamType:
                    if p[0] == pt["id"]:
                        if p[0] == 0 and args_num >= 6:
                            changes = []
                            for i in range(6):
                                if int(temp[p[1] + i]) > 0:
                                    changes.append(list(pt["params"].split('|'))[i] + '+' + temp[p[1]+i])
                                elif int(temp[p[1] + i]) < 0:
                                    changes.append(list(pt["params"].split('|'))[i] + temp[p[1]+i])
                            temp[p[1]] = '，'.join(changes)

                        elif p[0] == 14:
                            if int(temp[p[1]]) > 0:
                                temp[p[1]] = '+' + temp[p[1]]

                        elif p[0] == 16 and args_num >= 6:
                            changes = []
                            for i in range(6):
                                if int(temp[p[1] + i]) > 0:
                                    changes.append(list(pt["params"].split('|'))[i])
                            temp[p[1]] = '、'.join(changes)

                        elif p[0] == 22:
                            for item in stitem:
                                if item["id"] == int(temp[p[1]]):
                                    temp[p[1]] = item["cn"]
                                    break

                        elif p[0] == 24 and args_num >= 6:
                            changes = []
                            for i in range(6):
                                if int(temp[p[1] + i]) > 0:
                                    changes.append(list(pt["params"].split('|'))[i] + '-' + temp[p[1]+i])
                            temp[p[1]] = '，'.join(changes)

                        else:
                            # 普通参数类型处理
                            params = pt.get("params", "").split('|')
                            if params and int(temp[p[1]]) < len(params):
                                temp[p[1]] = params[int(temp[p[1]])]

                        break

            return [info.format(*temp).rstrip(), f'{effect_id}']

        except Exception as e:
            try:
                temp = []
                for i in range(args_num):
                    temp.append(skill.args_list.pop(0))
                return [info.format(*temp).rstrip(), f'{effect_id}']
            except Exception as e2:
                return [info.rstrip(), f'{effect_id}']

print("开始提取技能效果文本...")
generate_skill_effects()
print("技能效果提取完成！")



TAG_PATTERN = re.compile(r"(<indent=\d+>|<sprite=\d+>|<color=[^>]+>|</color>|<b>|</b>)")
RE_INDENT = re.compile(r"<indent=(\d+)>")
RE_SPRITE = re.compile(r"<sprite=(\d+)>")
RE_COLOR_OPEN = re.compile(r"<color=([^>]+)>")

def parse_line_segments_and_sprites(line: str):
    segments = []
    sprites = []
    color_stack = []
    bold = False

    def emit_text(text: str):
        if text == "":
            return
        segments.append({
            "text": text,
            "color": color_stack[-1] if color_stack else None,
            "bold": bold or None,
        })

    parts = TAG_PATTERN.split(line)
    for part in parts:
        if not part:
            continue
        if part.startswith("<indent="):
            # handled at line level; ignore here
            continue
        if part.startswith("<sprite="):
            try:
                sprite_id = int(RE_SPRITE.match(part).group(1))
            except Exception:
                sprite_id = None
            sprites.append(sprite_id)
            continue
        if part.startswith("<color="):
            m = RE_COLOR_OPEN.match(part)
            color_stack.append(m.group(1) if m else None)
            continue
        if part == "</color>":
            if color_stack:
                color_stack.pop()
            continue
        if part == "<b>":
            bold = True
            continue
        if part == "</b>":
            bold = False
            continue
        # plain text
        emit_text(part)

    # 规范化：去掉 None 字段
    for seg in segments:
        if "bold" in seg and seg["bold"] is None:
            del seg["bold"]
        if "color" in seg and seg["color"] is None:
            del seg["color"]
    return segments, sprites

def parse_rich_text_to_tree(text: str, indent_unit: int = 16) -> list:
    lines = text.replace("\r\n", "\n").split("\n")
    root = {"level": -1, "children": []}
    stack = [root]

    for raw in lines:
        # level
        indents = RE_INDENT.findall(raw)
        level = int(indents[-1]) // indent_unit if indents else 0
        segments, sprites = parse_line_segments_and_sprites(raw)
        # 跳过空白行（既无文字段也无精灵）
        if not segments and not sprites:
            continue
        node = {"level": level, "sprites": sprites or [], "segments": segments, "children": []}

        # attach to proper parent
        while stack and stack[-1]["level"] >= level:
            stack.pop()
        stack[-1]["children"].append(node)
        stack.append(node)

    return root["children"]

def export_rich_text(text: str, output_json_path: str = None, indent_unit: int = 16):
    """从富文本字符串解析为层级 JSON。

    参数:
      - text: 含 <indent=>/<sprite=>/<color=>/<b> 标签的原始富文本
      - output_json_path: 可选，若提供则将结果写入该路径
      - indent_unit: 一个缩进层级对应的数值（默认 16）

    返回: 树状结构(list)
    """
    tree = parse_rich_text_to_tree(text, indent_unit=indent_unit)
    if output_json_path:
        with open(output_json_path, "w", encoding="utf-8") as f:
            json.dump(tree, f, ensure_ascii=False)
    return tree

input_json_path = str(data_path / "petEffectIcon.json")
output_json_path = str(data_path / "rich_text_tree.json")

with open(input_json_path, "r", encoding="utf-8") as f:
    data = flex_load(f)

new_data = []
for item in data["data"]:
    if item["petid"] != 4447:
        tree = export_rich_text(item["Desc"])
    else:
        tree = [
            {
                "level": 1,
                "sprites": [
                    0
                ],
                "segments": [
                    {
                        "text": "触发效果："
                    }
                ],
                "children": [
                    {
                        "level": 2,
                        "sprites": [
                            3
                        ],
                        "segments": [
                            {
                                "text": "自身技能命中时"
                            },
                            {
                                "text": "消除",
                                "color": "#64F9FA"
                            },
                            {
                                "text": "对手所有"
                            },
                            {
                                "text": "护盾",
                                "bold": True
                            },
                            {
                                "text": "效果"
                            }
                        ],
                        "children": [
                            {
                                "level": 3,
                                "sprites": [
                                    4
                                ],
                                "segments": [
                                    {
                                        "text": "消除成功则"
                                    },
                                    {
                                        "text": "获得",
                                        "color": "#64F9FA"
                                    },
                                    {
                                        "text": "等量的"
                                    },
                                    {
                                        "text": "护盾",
                                        "bold": True
                                    },
                                    {
                                        "text": "值并"
                                    },
                                    {
                                        "text": "附加",
                                        "color": "#64F9FA"
                                    },
                                    {
                                        "text": "等量的"
                                    },
                                    {
                                        "text": "固定伤害",
                                        "bold": True
                                    }
                                ]
                            }
                        ]
                    }
                ]
            },
            {
                "level": 1,
                "sprites": [
                    0
                ],
                "segments": [
                    {
                        "text": "战阶结束效果："
                    }
                ],
                "children": [
                    {
                        "level": 2,
                        "sprites": [
                            3
                        ],
                        "segments": [
                            {
                                "text": "战斗阶段结束时"
                            },
                            {
                                "text": "恢复",
                                "color": "#64F9FA"
                            },
                            {
                                "text": "等同于自身当前护盾值的"
                            },
                            {
                                "text": "体力",
                                "bold": True
                            }
                        ],
                        "children": [
                        ]
                    }
                ]
            }
        ]
    temp = {}
    temp["id"] = item["petid"]
    temp["pve"] = item["affectedBoss"]
    temp["text"] = tree
    new_data.append(temp)

os.makedirs(os.path.dirname(output_json_path), exist_ok=True)
with open(output_json_path, "w", encoding="utf-8") as f:
    json.dump(new_data, f, ensure_ascii=False)



import simplejson as json

def db_achievements():
    with open(data_path / "achievements.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    achievements = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS achievements (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                desc1 TEXT NOT NULL,        -- 
                bid INTEGER NOT NULL,  -- 
                desc2 TEXT NOT NULL,  -- 
                rid INTEGER NOT NULL,  -- 
                is_single INTEGER NOT NULL,  -- 
                _text TEXT NOT NULL,  -- 
                is_show_pro INTEGER NOT NULL,  -- 
                ability_title INTEGER NOT NULL,  -- 
                achievement_point INTEGER NOT NULL,  -- 
                desc TEXT NOT NULL,  -- 
                id INTEGER NOT NULL,  -- 
                spe_name_bonus INTEGER NOT NULL,  -- 
                threshold TEXT NOT NULL,  -- 
                abtext TEXT NOT NULL,  -- 
                ach_name TEXT NOT NULL,  -- 
                hide INTEGER NOT NULL,  -- 
                proicon INTEGER NOT NULL,  -- 
                title TEXT NOT NULL,  -- 
                title_color TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"achievements_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in achievements:
        desc1 = i.get("Desc", '')
        bid = i.get("ID", 0)
        Branches = i.get("Branches", [])
        for j in Branches:
            # 官方/适配：{"Branch": [...]}；旧 bytes 兜底：直接是 [...]
            if isinstance(j, dict):
                branch_items = j.get("Branch", [])
            elif isinstance(j, list):
                branch_items = j
            else:
                continue
            if not isinstance(branch_items, list):
                continue
            for k in branch_items:
                if not isinstance(k, dict):
                    continue
                desc2 = k.get("Desc", '')
                rid = k.get("ID", 0)
                is_single = k.get("IsSingle", 0)
                _text = k.get("_text", '')
                is_show_pro = k.get("isShowPro", 0)
                Rule = k.get("Rule", [])
                if not isinstance(Rule, list):
                    Rule = []
                for l in Rule:
                    if not isinstance(l, dict):
                        continue
                    try:
                        ability_title = l.get("AbilityTitle", 0)
                        achievement_point = l.get("AchievementPoint", 0)
                        desc = l.get("Desc", '')
                        id = l.get("ID", 0)
                        spe_name_bonus = l.get("SpeNameBonus", 0)
                        threshold = l.get("Threshold", '')
                        abtext = l.get("abtext", '')
                        ach_name = l.get("achName", '')
                        hide = l.get("hide", 0)
                        proicon = l.get("proicon", 0)
                        title = l.get("title", '')
                        title_color = l.get("titleColor", '')
                        cursor.execute("""
                            INSERT INTO achievements (desc1, bid, desc2, rid, is_single, _text, is_show_pro, ability_title, achievement_point, desc, id, spe_name_bonus, threshold, abtext, ach_name, hide, proicon, title, title_color)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,(desc1, bid, desc2, rid, is_single, _text, is_show_pro, ability_title, achievement_point, desc, id, spe_name_bonus, threshold, abtext, ach_name, hide, proicon, title, title_color)
                        )
                    except Exception as e:
                        print(f"❌ 插入数据失败：{e}，数据内容：{l}")
    conn.commit()

db_achievements()

def db_archive():
    with open(data_path / "archivesBook.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]
    with open(data_path / "archivesStory.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root2 = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS book (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                bookid INTEGER NOT NULL,        -- 
                chapterid INTEGER NOT NULL,        -- 
                chaptername TEXT NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                txt TEXT NOT NULL,        -- 
                txtdivide TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            create_table_sql = """
            CREATE TABLE IF NOT EXISTS story (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                classid INTEGER NOT NULL,        -- 
                classname TEXT NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                isrec INTEGER NOT NULL,        -- 
                monid INTEGER NOT NULL,        -- 
                monname TEXT NOT NULL,        -- 
                samemonid TEXT NOT NULL,        -- 
                storyid INTEGER NOT NULL,        -- 
                txt TEXT NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"archive_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root1:
        try:
            bookid = i.get("bookid", 0)
            chapterid = i.get("chapterid", 0)
            chaptername = i.get("chaptername", "")
            id = i.get("id", 0)
            txt = json_text(i.get("txt", []))
            txtdivide = json_text(i.get("txtdivide", []))
            cursor.execute("""
                INSERT INTO book (bookid, chapterid, chaptername, id, txt, txtdivide)
                VALUES (?, ?, ?, ?, ?, ?)
                """, (bookid, chapterid, chaptername, id, txt, txtdivide)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root2:
        try:
            classid = i.get("classid", 0)
            classname = i.get("classname", "")
            id = i.get("id", 0)
            isrec = i.get("isrec", 0)
            monid = i.get("monid", 0)
            monname = i.get("monname", "")
            samemonid = json_text(i.get("samemonid") or [])
            storyid = i.get("storyid", 0)
            txt = i.get("txt", "")
            cursor.execute("""
                INSERT INTO story (classid, classname, id, isrec, monid, monname, samemonid, storyid, txt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (classid, classname, id, isrec, monid, monname, samemonid, storyid, txt)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()

db_archive()

def db_buff():
    with open(data_path / "buff.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["data"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS buff (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                desc TEXT NOT NULL,        -- 
                tag TEXT NOT NULL,        -- 
                desc_tag TEXT NOT NULL,        -- 
                icon INTEGER NOT NULL,        -- 
                icontype INTEGER NOT NULL,        -- 
                id INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"buff_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            desc = i.get("Desc", "")
            tag = i.get("Tag", "")
            desc_tag = i.get("desc_tag", "")
            icon = i.get("icon") or []
            if len(icon) > 0:
                icon = icon[0]
            else:
                icon = 0
            icontype = i.get("icontype", 0)
            id = i.get("id", 0)
            cursor.execute("""
                INSERT INTO buff (desc, tag, desc_tag, icon, icontype, id)
                VALUES (?, ?, ?, ?, ?, ?)
                """, (desc, tag, desc_tag, icon, icontype, id)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()

db_buff()

def db_cloth():
    with open(data_path / "suit.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]
    with open(data_path / "equip.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root2 = data["root"]
    with open(data_path / "itemsOptimizeCatItems1.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root3 = data["root"]
    with open(data_path / "itemsOptimizeCatItems13.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root4 = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS cloth (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                is_suit INTEGER NOT NULL,        -- 
                name TEXT NOT NULL,  -- 
                id INTEGER NOT NULL,  -- 
                suitdes TEXT NOT NULL,  -- 
                cloths TEXT NOT NULL,  -- 
                item_id INTEGER NOT NULL,  -- 
                desc TEXT NOT NULL,  -- 
                rank_desc TEXT NOT NULL,  -- 
                type TEXT NOT NULL,  -- 
                suit_id INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"cloth_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root1:
        try:
            name = i.get("name", '')
            id = i.get("id", 0)
            suitdes = i.get("suitdes", '')
            cloths = json_text(i.get("cloths", ''))
            item_id = 0
            desc = ''
            rank_desc = ''
            type = ''
            suit_id = 0
            for j in root2:
                if j.get("SuitID", 0) == id:
                    desc = j.get("Desc", '')
                    break
            cursor.execute("""
                INSERT INTO cloth (is_suit, name, id, suitdes, cloths, item_id, desc, rank_desc, type, suit_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (1, name, id, suitdes, cloths, item_id, desc, rank_desc, type, suit_id)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root3 + root4:
        try:
            name = i.get("Name", '')
            id = 0
            suitdes = ''
            cloths = ''
            item_id = i.get("ID", 0)
            desc = ''
            rank_desc = ''
            type = i.get("type", '')
            suit_id = 0
            for j in root2:
                if j.get("ItemID", 0) == item_id:
                    desc = j.get("Desc", '')
                    rank_desc = j.get("Rank", [])[0]["Desc"]
                    if rank_desc == desc:
                        rank_desc = ''
                    suit_id = j.get("SuitID", 0)
                    break
            if suit_id == 0:
                for j in root1:
                    if item_id in j.get("cloths", []):
                        suit_id = j.get("id", 0)
                        break
            cursor.execute("""
                INSERT INTO cloth (is_suit, name, id, suitdes, cloths, item_id, desc, rank_desc, type, suit_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (0, name, id, suitdes, cloths, item_id, desc, rank_desc, type, suit_id)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_cloth()
def db_effectag():
    with open(data_path / "effectag.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["data"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS effectag (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                id INTEGER NOT NULL,        -- 
                tag TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"effectag_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            id = i.get("id", 0)
            tag = i.get("tag", '')
            cursor.execute("""
                INSERT INTO effectag (id, tag)
                VALUES (?, ?)
                """,(id, tag)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_effectag()
def db_effectbuff():
    with open(data_path / "effectbuff.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]["Buff"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS effectbuff (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                Desc TEXT NOT NULL,        -- 
                ID INTEGER NOT NULL,        -- 
                Kind INTEGER NOT NULL,        -- 
                Name TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"effectbuff_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            Desc = i.get("Desc", '')
            ID = i.get("ID", 0)
            Kind = i.get("Kind", 0)
            Name = i.get("Name", '')
            cursor.execute("""
                INSERT INTO effectbuff (Desc, ID, Kind, Name)
                VALUES (?, ?, ?, ?)
                """,(Desc, ID, Kind, Name)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_effectbuff()
def db_effectDes():
    with open(data_path / "effectDes.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root_block = data.get("root") or {}
    if isinstance(root_block, dict):
        root1 = root_block.get("item") or []
    else:
        root1 = []
    with open(data_path / "battle_effects.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    # 官方：root[0].SubEffect；旧 bytes 兜底曾用 sub_effect
    root2 = []
    battle_root = data.get("root") or []
    if isinstance(battle_root, list) and battle_root:
        first = battle_root[0]
        if isinstance(first, dict):
            root2 = first.get("SubEffect") or first.get("sub_effect") or []
    if not isinstance(root2, list):
        root2 = []


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS effectDes (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                desc TEXT NOT NULL,        -- 
                icon INTEGER NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                kind INTEGER NOT NULL,        -- 
                kinddes TEXT NOT NULL,        -- 
                link TEXT NOT NULL,        -- 
                monster TEXT NOT NULL,        -- 
                tab INTEGER NOT NULL,  -- 
                signbuff TEXT NOT NULL DEFAULT '[]'  -- 对应 signIcon_fight 的图标 id，JSON 数组字符串，如 ["223_1"]
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"effectDes_{version1}.db")  # CI 输出路径

    # 重建前先读旧的 signbuff，避免把手工微调冲掉
    _prev_signbuff = {}
    try:
        # 配置版本号升版后 DB_PATH 会变成新文件名；此时退回同目录里最新的 effectDes_*.db 当基线，
        # 否则手工微调的 signbuff 会在升版那一刻全部丢失。
        _baseline_path = DB_PATH
        if not os.path.exists(_baseline_path):
            _db_dir = os.path.dirname(DB_PATH) or "."
            _cands = sorted(
                _n for _n in os.listdir(_db_dir)
                if _n.startswith("effectDes_") and _n.endswith(".db")
                and os.path.join(_db_dir, _n) != DB_PATH
            )
            if _cands:
                _baseline_path = os.path.join(_db_dir, _cands[-1])
                print(f"[i] effectDes 基线改用 {_cands[-1]}（{os.path.basename(DB_PATH)} 尚不存在）")
        if os.path.exists(_baseline_path):
            _old_conn = sqlite3.connect(_baseline_path)
            _old_cols = [r[1] for r in _old_conn.execute("PRAGMA table_info(effectDes)").fetchall()]
            if "signbuff" in _old_cols:
                for _old_id, _old_kd, _old_val in _old_conn.execute(
                        "SELECT id, kinddes, signbuff FROM effectDes").fetchall():
                    if _old_val and _old_val not in ("", "[]"):
                        _prev_signbuff[(int(_old_id), _old_kd or "")] = _old_val
            _old_conn.close()
    except Exception as e:
        print(f"⚠ 读取旧 signbuff 失败：{e}")


    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    # 老库没有 signbuff 列时补上（CREATE TABLE IF NOT EXISTS 不会改已存在的表）
    _cols = [r[1] for r in cursor.execute("PRAGMA table_info(effectDes)").fetchall()]
    if "signbuff" not in _cols:
        cursor.execute("ALTER TABLE effectDes ADD COLUMN signbuff TEXT NOT NULL DEFAULT '[]'")
        conn.commit()

    for i in root1:
        try:
            desc = i.get("desc", '')
            icon = i.get("icon", 0)
            id = i.get("id", 0)
            kind = i.get("kind", 0)
            kinddes = i.get("kinddes", '')
            link = i.get("link", '')
            monster = i.get("monster", '')
            tab = i.get("tab", 0)
            cursor.execute("""
                INSERT INTO effectDes (desc, icon, id, kind, kinddes, link, monster, tab)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,(desc, icon, id, kind, kinddes, link, monster, tab)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root2:
        if not isinstance(i, dict):
            continue
        try:
            # 兼容 PascalCase（官方）与旧 lowercase（早期 bytes 解析）
            icon = i.get("ID", i.get("id", 0))
            kinddes = i.get("Name", i.get("name", ''))
            desc = ''
            id = 0
            kind = 0
            link = ''
            monster = ''
            res = i.get("Efftype", i.get("efftype", 2))  # 0控制抗性，1弱化抗性
            a1 = i.get("Ctrl", i.get("ctrl", 0))
            a2 = i.get("Weaken", i.get("weaken", 0))
            a3 = i.get("Dependent", i.get("dependent", 0))
            a4 = i.get("Restriction", i.get("restriction", 0))
            a5 = i.get("Derivation", i.get("derivation", 0))
            tab = - (res*100000 + a1*10000 + a2*1000 + a3*100 + a4*10 + a5)
            flag = True
            for j in root1:
                if j.get("kinddes", 0) == kinddes:
                    desc = j.get("desc", '')
                    id = j.get("id", 0)
                    kind = j.get("kind", 0)
                    link = j.get("link", '')
                    monster = j.get("monster", '')
                    flag = False
                    break
            if flag:
                for j in root1:
                    if j.get("icon", 0) == icon:
                        desc = j.get("desc", '')
                        id = j.get("id", 0)
                        kind = j.get("kind", 0)
                        link = j.get("link", '')
                        monster = j.get("monster", '')
                        flag = False
                        break
            cursor.execute("""
                INSERT INTO effectDes (desc, icon, id, kind, kinddes, link, monster, tab)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,(desc, icon, id, kind, kinddes, link, monster, tab)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()

    # 从官方 DefaultPackage manifest 提取实际存在的 battleeffect/signbuff/*.png 文件名；
    # 避免像 243（神代元素）这种只有 243_xxx 后缀图、无裸 243.png 的条目写入 404 图标。
    _valid_sb: set[str] = set()
    _default_manifest = globals().get("manifest")
    if isinstance(_default_manifest, dict):
        for _a in (_default_manifest.get("PackageAssetInfos") or ()):
            if not isinstance(_a, dict):
                continue
            _p = (_a.get("AssetPath") or "").replace("\\", "/").lower()
            if "/battleeffect/signbuff/" in _p and _p.endswith(".png"):
                _stem = os.path.splitext(os.path.basename(_p))[0].strip()
                if _stem:
                    _valid_sb.add(_stem)

    # 把旧库里的 signbuff 值搬回来（手工微调优先于自动映射；同时剔除官方包里不存在的无效 token）
    if _prev_signbuff:
        _restored = 0
        _pruned = 0
        for _rid, _row_id, _row_kd in cursor.execute(
                "SELECT rowid, id, kinddes FROM effectDes").fetchall():
            _keep = _prev_signbuff.get((int(_row_id), _row_kd or ""))
            if not _keep:
                continue
            if _valid_sb:
                try:
                    _parsed = json.loads(_keep)
                except Exception:
                    _parsed = None
                if isinstance(_parsed, list):
                    _filtered = [
                        _t for _t in _parsed
                        if isinstance(_t, str) and (_t == "" or _t.strip().lower() in _valid_sb)
                    ]
                    if len(_filtered) != len(_parsed):
                        _pruned += len(_parsed) - len(_filtered)
                        _keep = json.dumps(_filtered, ensure_ascii=False)
            cursor.execute("UPDATE effectDes SET signbuff = ? WHERE rowid = ?", (_keep, _rid))
            _restored += 1
        conn.commit()
        if _restored:
            print(f"✅ effectDes.signbuff 已沿用旧库 {_restored} 行（剔除无效 token {_pruned} 个）")

    # ---- signbuff：按 signIcon_fight 把图标 id 补进 effectDes（只更新能匹配到的行）----
    # 规则：① spicon 非空时用 sptips 的「层数_名字」匹配 → 存 "{id}_{图标号}"
    #       （图标号由 spicon 的「层数_图号」映射，缺省用层数），优先级最高；
    #       ② dec == kinddes → 存该行 id，但当该 id 已被 _N 覆盖时丢弃（只留 "163_1"）；
    #       ③ 若已加载官方 DefaultPackage manifest，仅保留官方资源包里实际存在的 PNG。
    # 默认只填空值，避免覆盖手工微调；SIGNBUFF_REFRESH=1 时全部按配置重刷。
    try:
        with open(data_path / "signIcon_fight.json", 'r', encoding='utf-8') as f:
            sign_data = flex_load(f)
        sign_root = sign_data.get("root") or []
        if isinstance(sign_root, dict):
            sign_root = sign_root.get("item") or []
        sign_by_dec, sign_by_sptips = {}, {}
        for _it in sign_root:
            if not isinstance(_it, dict):
                continue
            _sid = _it.get("id")
            if _sid is None:
                continue
            _dec = (_it.get("dec") or "").strip()
            if _dec:
                sign_by_dec.setdefault(_dec, []).append(str(_sid))
            _spicon = [x for x in (_it.get("spicon") or []) if isinstance(x, str) and x]
            _sptips = [x for x in (_it.get("sptips") or []) if isinstance(x, str) and x]
            if not _spicon or not _sptips:
                continue
            _icon_of_lv = {}
            for _s in _spicon:
                _p = _s.split("_")
                if len(_p) == 2 and _p[0].strip().isdigit():
                    _icon_of_lv[_p[0].strip()] = _p[1].strip()
            for _s in _sptips:
                if "_" not in _s:
                    continue
                _lv, _name = _s.split("_", 1)
                _lv, _name = _lv.strip(), _name.strip()
                if not _name:
                    continue
                sign_by_sptips.setdefault(_name, []).append(f"{_sid}_{_icon_of_lv.get(_lv, _lv)}")
        _refresh = os.getenv("SIGNBUFF_REFRESH", "0") not in ("0", "", "false", "False")
        _updated = 0
        for _rowid, _kdes, _cur_val in cursor.execute(
                "SELECT rowid, kinddes, COALESCE(signbuff, '[]') FROM effectDes").fetchall():
            _key = (_kdes or "").strip()
            if not _key:
                continue
            # sptips（带 _N 后缀）优先：同名时只保留 "163_1"，不再保留 "163"
            _val = list(sign_by_sptips.get(_key) or [])
            _covered = {_v.split("_")[0] for _v in _val if "_" in _v}
            for _v in (sign_by_dec.get(_key) or []):
                if _v not in _covered and _v not in _val:
                    _val.append(_v)
            if _valid_sb:
                _val = [_v for _v in _val if _v.strip().lower() in _valid_sb]
            if not _val:
                continue
            if (not _refresh) and _cur_val not in ("", "[]"):
                continue
            cursor.execute("UPDATE effectDes SET signbuff = ? WHERE rowid = ?",
                           (json.dumps(_val, ensure_ascii=False), _rowid))
            _updated += 1
        conn.commit()
        if _updated:
            print(f"✅ effectDes.signbuff 已映射 {_updated} 行（signIcon_fight {len(sign_root)} 条）")
    except Exception as e:
        print(f"❌ effectDes.signbuff 映射失败：{e}")

db_effectDes()

def db_effectIcon():
    with open(data_path / "effectIcon.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]["effect"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS effectIcon (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                analyze TEXT NOT NULL,        -- 
                args TEXT NOT NULL,        -- 
                come TEXT NOT NULL,        -- 
                des TEXT NOT NULL,        -- 
                tag TEXT NOT NULL,        -- 
                tips TEXT NOT NULL,        -- 
                kind TEXT NOT NULL,        -- 
                pet_id TEXT NOT NULL,        -- 
                specific_id TEXT NOT NULL,        -- 
                effect_id INTEGER NOT NULL,        -- 
                icon_id INTEGER NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                intensify INTEGER NOT NULL,        -- 
                is_adv INTEGER NOT NULL,        -- 
                label INTEGER NOT NULL,        -- 
                limited_type INTEGER NOT NULL,        -- 
                target INTEGER NOT NULL,        -- 
                to_ INTEGER NOT NULL,        -- 
                type INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"effectIcon_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            analyze = i.get("analyze", '')
            args = i.get("args", '')
            come = i.get("come", '')
            des = json_text(i.get("des", []))
            tag = json_text(i.get("tag", []))
            tips = i.get("tips", '')
            kind = json_text(i.get("kind", []))
            pet_id = json_text(i.get("pet_id", []))
            specific_id = json_text(i.get("specific_id", []))
            effect_id = i.get("effect_id", 0)
            icon_id = i.get("icon_id", 0)
            id = i.get("id", 0)
            intensify = i.get("intensify", 0)
            is_adv = i.get("is_adv", 0)
            label = i.get("label", 0)
            limited_type = i.get("limited_type", 0)
            target = i.get("target", 0)
            to_ = i.get("to", 0)
            type = i.get("type", 0)
            cursor.execute("""
                INSERT INTO effectIcon (analyze, args, come, des, tag, tips, kind, pet_id, specific_id, effect_id, icon_id, id, intensify, is_adv, label, limited_type, target, to_, type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(analyze, args, come, des, tag, tips, kind, pet_id, specific_id, effect_id, icon_id, id, intensify, is_adv, label, limited_type, target, to_, type)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_effectIcon()
def db_effectInfo():
    with open(data_path / "effectInfo.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]["effect"]
    temp = {"id": 21, "args_num": 3, "info": "作用{0}回合，每回合反弹对手1/{2}的伤害"}
    root1.append(temp)
    temp = {"id": 31, "args_num": 2, "info": "1回合做{0}次攻击"}
    root1.append(temp)
    temp = {"id": 41, "args_num": 2, "info": "{0}回合本方受到的火系攻击伤害减半"}
    root1.append(temp)
    temp = {"id": 42, "args_num": 2, "info": "{0}回合自己使用电招式伤害×2"}
    root1.append(temp)
    temp = {"id": 174, "args_num": 5, "info": "{0}回合内，若对手使用属性攻击则{3}%自身{1}等级+{4}"}
    root1.append(temp)
    root2 = data["root"]["param_type"]
    with open(data_path / "effectInfo_f.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root3 = data["root"]["Effect"]
    with open(data_path / "moves.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root4 = data["MovesTbl"]["Moves"]["Move"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS effect (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                analyze TEXT NOT NULL,        -- 
                info TEXT NOT NULL,        -- 
                f_info TEXT NOT NULL,        -- 
                param TEXT NOT NULL,        -- 
                args_num INTEGER NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                key TEXT NOT NULL,        -- 
                type INTEGER NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            create_table_sql = """
            CREATE TABLE IF NOT EXISTS param_type (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                id INTEGER NOT NULL,        -- 
                params TEXT NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"effectInfo_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root1:
        try:
            analyze = i.get("analyze", "")
            info = i.get("info", "")
            if analyze == "":
                for j in root3:
                    try:
                        if j.get("id", 0) == i.get("id", 0):
                            analyze = j.get("analyze", "")
                            info = j.get("info", "")
                            break
                    except Exception as e:
                        print(f"❌ 处理数据时出错：{e}，数据内容：{j}")
            f_info = ""
            for j in root4:
                try:
                    if j.get("ID", 0) == (i.get("id", 0) + 1000000):
                        f_info = j.get("des", "")
                        break
                except Exception as e:
                    print(f"❌ 处理数据时出错：{e}，数据内容：{j}")
            param = json_text(i.get("param", []))
            args_num = i.get("args_num", 0)
            id = i.get("id", 0)
            key = i.get("key", "")
            type = i.get("type", 0)
            cursor.execute("""
                INSERT INTO effect (analyze, info, f_info, param, args_num, id, key, type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (analyze, info, f_info, param, args_num, id, key, type)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root2:
        try:
            id = i.get("id", 0)
            params = i.get("params", "")
            cursor.execute("""
                INSERT INTO param_type (id, params)
                VALUES (?, ?)
                """, (id, params)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_effectInfo()
def db_gems():
    with open(data_path / "gems.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    gem = data["gems"]["gem"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS gems (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                category INTEGER NOT NULL,        -- 
                decompose_prob INTEGER NOT NULL,  -- 
                des TEXT NOT NULL,  -- 
                equit_lv1_cnt1 INTEGER NOT NULL,  -- 
                gid INTEGER NOT NULL,  -- 
                lv INTEGER NOT NULL,  -- 
                name TEXT NOT NULL,  -- 
                effect_id INTEGER NOT NULL,  -- 
                param INTEGER NOT NULL,  -- 
                upgrade_gem_id INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"gems_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    Des = ''
    Ugi = 0
    for i in gem:
        try:
            category = i.get("category", 0)
            decompose_prob = i.get("decompose_prob", 0)
            des = i.get("des", '')
            equit_lv1_cnt1 = i.get("equit_lv1_cnt1", 0)
            gid = i.get("gid", 0)
            if Ugi == gid:
                des = Des
            Des = des
            lv = i.get("lv", 0)
            name = i.get("name", '')
            effect_id = i["skill_effects"][0]["effect"]["effect_id"]
            try:
                param = i["skill_effects"][0]["effect"]["param"][0]
            except:
                param = 0
            upgrade_gem_id = i.get("upgrade_gem_id", 0)
            Ugi = upgrade_gem_id
            cursor.execute("""
                INSERT INTO gems (category, decompose_prob, des, equit_lv1_cnt1, gid, lv, name, effect_id, param, upgrade_gem_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(category, decompose_prob, des, equit_lv1_cnt1, gid, lv, name, effect_id, param, upgrade_gem_id)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_gems()
def db_items():
    with open(data_path / "itemsOptimizeCat.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]
    with open(data_path / "itemsTip.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    roots = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS items (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                ID INTEGER NOT NULL,        -- 
                Name TEXT NOT NULL,  -- 
                Max INTEGER NOT NULL,  -- 
                catName TEXT NOT NULL,  -- 
                url TEXT NOT NULL,  -- 
                LimitPetClass TEXT NOT NULL,  -- 
                des TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"items_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in reversed(root):
        with open(data_path / f"itemsOptimizeCatItems{i['ID']}.json", 'r', encoding='utf-8') as f:
            data = flex_load(f)
        r = data["root"]
        for j in r:
            try:
                ID = j.get("ID", 0)
                Name = j.get("Name", '')
                Max = j.get("Max", 0)
                if Max == 0:
                    Max = i["Max"]
                if Max == -294967296:
                    Max = 4000000000
                catName = i.get("Name", '')
                url = i.get("url", 'undefined').lower()
                LimitPetClass = j.get("LimitPetClass", '')
                des = ''
                for k in roots:
                    if k["id"] == ID:
                        des = k.get("des", '')
                        break
                cursor.execute("""
                    INSERT INTO items (ID, Name, Max, catName, url, LimitPetClass, des)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,(ID, Name, Max, catName, url, LimitPetClass, des)
                )
            except Exception as e:
                print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_items()
export_swf_to_png(ffdec_jar_path=FFDEC_JAR_PATH)
def db_jb():
    with open(data_path / "partner.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS jb (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,        -- 
                partnerName TEXT NOT NULL,        -- 
                partnerMonsterId TEXT NOT NULL,        -- 
                cost INTEGER NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"jb_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            type = i.get("type", "")
            partnerName = i.get("partnerName", "")
            partnerMonsterId = json_text(i.get("partnerMonsterId", []))
            cost = i.get("cost", 0)
            cursor.execute("""
                INSERT INTO jb (type, partnerName, partnerMonsterId, cost)
                VALUES (?, ?, ?, ?)
                """, (type, partnerName, partnerMonsterId, cost)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_jb()
def db_mintmark():
    with open(data_path / "mintmark.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["MintMarks"]["MintMark"]
    root2 = data["MintMarks"]["MintMarkClass"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS MintMark (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                AttriValue TEXT NOT NULL,        -- 
                BaseAttriValue TEXT NOT NULL,        -- 
                Connect INTEGER NOT NULL,        -- 
                Des TEXT NOT NULL,        -- 
                EffectDes TEXT NOT NULL,        -- 
                ExtraAttriValue TEXT NOT NULL,        -- 
                Grade INTEGER NOT NULL,        -- 
                Hide INTEGER NOT NULL,        -- 
                ID INTEGER NOT NULL,        -- 
                Level INTEGER NOT NULL,        -- 
                Max INTEGER NOT NULL,        -- 
                MaxAttriValue TEXT NOT NULL,        -- 
                MintmarkClass INTEGER NOT NULL,        -- 
                MonsterID TEXT NOT NULL,        -- 
                Quality INTEGER NOT NULL,        -- 
                Rare INTEGER NOT NULL,        -- 
                Rarity INTEGER NOT NULL,        -- 
                TotalConsume INTEGER NOT NULL,        -- 
                Type INTEGER NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            create_table_sql = """
            CREATE TABLE IF NOT EXISTS MintMarkClass (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                ClassName TEXT NOT NULL,        -- 
                ID INTEGER NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"mintmark_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root1:
        try:
            AttriValue = [0, 0, 0, 0, 0, 0]
            BaseAttriValue = i.get("BaseAttriValue") or []
            Connect = i.get("Connect", 0)
            Des = i.get("Des", "")
            EffectDes = i.get("EffectDes", "")
            ExtraAttriValue = i.get("ExtraAttriValue") or []
            Grade = i.get("Grade", 0)
            Hide = i.get("Hide", 0)
            ID = i.get("ID", 0)
            Level = i.get("Level", 0)
            Max = i.get("Max", 0)
            MaxAttriValue = i.get("MaxAttriValue") or []
            MintmarkClass = i.get("MintmarkClass", 0)
            MonsterID = json_text(i.get("MonsterID") or [])
            Quality = i.get("Quality", 0)
            Rare = i.get("Rare", 0)
            Rarity = i.get("Rarity", 0)
            TotalConsume = i.get("TotalConsume", 0)
            Type = i.get("Type", 0)
            if Grade == 0:
                matches = re.findall(r"(\D+)\+(\d+)", EffectDes)
                attr_list = [[key.strip(), int(value)] for key, value in matches]
                for j in attr_list:
                    match(j[0]):
                        case "攻击":
                            AttriValue[0] += j[1]
                        case "防御":
                            AttriValue[1] += j[1]
                        case "特攻":
                            AttriValue[2] += j[1]
                        case "特防":
                            AttriValue[3] += j[1]
                        case "速度":
                            AttriValue[4] += j[1]
                        case "体力":
                            AttriValue[5] += j[1]
                        case "全属性":
                            for k in range(6):
                                AttriValue[k] += j[1]
            else:
                AttriValue = MaxAttriValue
                for j in range(len(ExtraAttriValue)):
                    AttriValue[j] += ExtraAttriValue[j]
            AttriValue = str(AttriValue)
            BaseAttriValue = str(BaseAttriValue)
            ExtraAttriValue = str(ExtraAttriValue)
            MaxAttriValue = str(MaxAttriValue)
            cursor.execute("""
                INSERT INTO MintMark (AttriValue, BaseAttriValue, Connect, Des, EffectDes, ExtraAttriValue, Grade, Hide, ID, Level, Max, MaxAttriValue, MintmarkClass, MonsterID, Quality, Rare, Rarity, TotalConsume, Type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (AttriValue, BaseAttriValue, Connect, Des, EffectDes, ExtraAttriValue, Grade, Hide, ID, Level, Max, MaxAttriValue, MintmarkClass, MonsterID, Quality, Rare, Rarity, TotalConsume, Type)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root2:
        try:
            ClassName = i.get("ClassName", "")
            ID = i.get("ID", 0)
            cursor.execute("""
                INSERT INTO MintMarkClass (ClassName, ID)
                VALUES (?, ?)
                """, (ClassName, ID)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()

db_mintmark()

def db_moves():
    with open(data_path / "moves_done.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    move = data["root"]["moves"]["move"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS moves (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                accuracy INTEGER NOT NULL,        -- 
                atk_num INTEGER NOT NULL,  -- 
                atk_type INTEGER NOT NULL,  -- 
                category INTEGER NOT NULL,  -- 
                crit_rate INTEGER NOT NULL,  -- 
                friend_side_effect TEXT NOT NULL,  -- 
                friend_side_effect_arg TEXT NOT NULL,  -- 
                id INTEGER NOT NULL,  -- 
                max_pp INTEGER NOT NULL,  -- 
                mon_id INTEGER NOT NULL,  -- 
                must_hit INTEGER NOT NULL,  -- 
                name TEXT NOT NULL,  -- 
                power INTEGER NOT NULL,        -- 
                priority INTEGER NOT NULL,        -- 
                side_effect TEXT NOT NULL,        -- 
                side_effect_arg TEXT NOT NULL,        -- 
                type INTEGER NOT NULL,        -- 
                info TEXT NOT NULL,        -- 
                ordinary INTEGER NOT NULL,        -- 
                hide TEXT NOT NULL,        -- 
                EffectText TEXT NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"moves_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in move:
        try:
            accuracy = i.get("accuracy", 100)
            atk_num = i.get("atk_num", 0)
            atk_type = i.get("atk_type", 0)
            category = i.get("category", 0)
            crit_rate = i.get("crit_rate", 1)
            friend_side_effect = json_text(i.get("friend_side_effect", []))
            friend_side_effect_arg = json_text(i.get("friend_side_effect_arg", []))
            id = i.get("id", 0)
            max_pp = i.get("max_pp", 0)
            mon_id = i.get("mon_id", 0)
            must_hit = i.get("must_hit", 0)
            name = i.get("name", '')
            power = i.get("power", 0)
            priority = i.get("priority", 0)
            side_effect = json_text(i.get("side_effect", []))
            side_effect_arg = json_text(i.get("side_effect_arg", []))
            type = i.get("type", 0)
            info = i.get("info", '')
            ordinary = i.get("ordinary", 0)
            hide = i.get("hide", '')
            EffectText = json_text(i.get("EffectText", []))
            cursor.execute("""
                INSERT INTO moves (accuracy, atk_num, atk_type, category, crit_rate, friend_side_effect, friend_side_effect_arg, id, max_pp, mon_id, must_hit, name, power, priority, side_effect, side_effect_arg, type, info, ordinary, EffectText, hide)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(accuracy, atk_num, atk_type, category, crit_rate, friend_side_effect, friend_side_effect_arg, id, max_pp, mon_id, must_hit, name, power, priority, side_effect, side_effect_arg, type, info, ordinary, EffectText, hide)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_moves()
def db_new_moves():
    with open(data_path / "sp_hide_moves.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]["ShowMoves"]
    root2 = data["root"]["SpMoves"]
    with open(data_path / "sp_hide_moves_shop.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root3 = data["root"]
    with open(data_path / "battlepass_shop.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root4 = data["root"]
    with open(data_path / "partnerEffectUpgrade.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root5 = data["root"]
    with open(data_path / "partner.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root6 = data["root"]
    with open(data_path / "exchange_clt.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root7 = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS new_moves (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                id INTEGER NOT NULL,        -- 
                name TEXT NOT NULL,        -- 
                number INTEGER NOT NULL,        -- 
                monster INTEGER NOT NULL,        -- 
                moves INTEGER NOT NULL,        -- 
                movesname TEXT NOT NULL,        -- 
                movetype INTEGER NOT NULL,        -- 
                coinid INTEGER NOT NULL,        -- 
                price INTEGER NOT NULL,        -- 
                ps TEXT NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"new_moves_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in reversed(root1 + root2):
        try:
            id = i.get("item", 0)
            name = i.get("itemname", "")
            name = ''.join(name.split())
            if name == '完成精灵觉醒':
                continue
            number = i.get("itemnumber", 0)
            monster = i.get("monster", 0)
            moves = i.get("moves", 0)
            movesname = i.get("movesname", "")
            movesname = ''.join(movesname.split())
            movetype = i.get("movetype", 0)
            coinid = 0
            price = 0
            ps = '活动获得'
            for j in root3:
                if j.get("ItemId", "") == id:
                    coinid = j.get("CoinId", 0)
                    price = j.get("Price", 0)
                    ps = '微光秘境'
                    break
            for j in root4:
                comm = j.get("commodity", "")
                if comm:
                    mid_num = int(comm.split("_")[1])
                    if mid_num == id:
                        coinid = j.get("consumeitemid", 0)
                        price = j.get("price", 0)
                        ps = '通行证'
                        break
            for j in root5:
                if j.get("monID", 0) == monster:
                    skill = j.get("skill") or []
                    if str(moves) in skill:
                        ps = '契约伙伴'
                        for k in root6:
                            if monster in k.get("partnerMonsterId", []):
                                coinid = 1722827
                                price = k.get("cost", 0)
                                break
                        break
            for j in root7:
                if j.get("realid", 0) == id:
                    coinid = j.get("coinid", 0)
                    price = j.get("price", 0)
                    ps = '功勋商店'
                    break
            cursor.execute("""
                INSERT INTO new_moves (id, name, number, monster, moves, movesname, movetype, coinid, price, ps)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (id, name, number, monster, moves, movesname, movetype, coinid, price, ps)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()

db_new_moves()

def db_petEffectIcon():
    with open(data_path / "petEffectIcon.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["data"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS petEffectIcon (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                id INTEGER NOT NULL,        -- 
                pve INTEGER NOT NULL,  -- 
                text TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"petEffectIcon_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            id = i.get('petid', 0)
            pve = i.get('affectedBoss', 0)
            text = i.get('Desc', "")
            cursor.execute("""
                INSERT INTO petEffectIcon (id, pve, text)
                VALUES (?, ?, ?)
                """, (id, pve, text)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_petEffectIcon()
def db_pet_skin():
    with open(data_path / "pet_skin.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]
    with open(data_path / "pet_skin_rewardtype.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root2 = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS pet_skin (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                Go TEXT NOT NULL,        -- 
                GoType TEXT NOT NULL,        -- 
                ID INTEGER NOT NULL,        -- 
                Jumptarget INTEGER NOT NULL,        -- 
                MonID INTEGER NOT NULL,        -- 
                Name TEXT NOT NULL,        -- 
                SkinKindID INTEGER NOT NULL,        -- 
                SkinKindLifeTime INTEGER NOT NULL,        -- 
                SkinKindSkinType TEXT NOT NULL,        -- 
                SkinKindType INTEGER NOT NULL,        -- 
                SkinKindYear INTEGER NOT NULL,        -- 
                Type INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"pet_skin_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root1:
        try:
            Go = i.get("Go", '')
            GoType = i.get("GoType", '')
            ID = i.get("ID", 0)
            Jumptarget = i.get("Jumptarget", 0)
            MonID = i.get("MonID", 0)
            Name = i.get("Name", '')
            SkinKindID = i["SkinKind"][0]["ID"]
            SkinKindLifeTime = i["SkinKind"][0]["LifeTime"]
            SkinKindSkinType = str(i["SkinKind"][0]["SkinType"])
            for j in root2:
                try:
                    if str(j.get("id", 0)) == SkinKindSkinType:
                        SkinKindSkinType = j.get("name", '')
                        break
                except Exception as e:
                    print(f"❌ 插入数据失败：{e}，数据内容：{j}")
            SkinKindType = i["SkinKind"][0]["Type"]
            SkinKindYear = i["SkinKind"][0]["Year"]
            Type = i.get("Type", 0)
            cursor.execute("""
                INSERT INTO pet_skin (Go, GoType, ID, Jumptarget, MonID, Name, SkinKindID, SkinKindLifeTime, SkinKindSkinType, SkinKindType, SkinKindYear, Type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(Go, GoType, ID, Jumptarget, MonID, Name, SkinKindID, SkinKindLifeTime, SkinKindSkinType, SkinKindType, SkinKindYear, Type)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_pet_skin()
def db_pet_skin_poly():
    with open(data_path / "pet_skin_poly.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]

    # 精灵名（monsters.json）与皮肤名（pet_skin.json），用于把 id 补成可读信息
    pet_names = {}
    try:
        with open(data_path / "monsters.json", 'r', encoding='utf-8') as f:
            for p in flex_load(f)["Monsters"]["Monster"]:
                pet_names[p.get("ID", 0)] = p.get("DefName", '')
    except Exception as e:
        print(f"[warn] 读取 monsters.json 失败，pet_skin_poly 的精灵名留空：{e}")

    skin_info = {}
    try:
        with open(data_path / "pet_skin.json", 'r', encoding='utf-8') as f:
            skin_data = flex_load(f)
        # 适配后的格式是 {"root": [...]}；官方原始格式是 {"PetSkins": {"Skin": [...]}}
            skin_rows = skin_data.get("root")
            if skin_rows is None:
                skin_rows = (skin_data.get("PetSkins") or {}).get("Skin") or []
            for s in skin_rows:
                skin_info[s.get("ID", 0)] = {
                    "Name": s.get("Name", ''),
                    "MonID": s.get("MonID", 0),
                }
    except Exception as e:
        print(f"[warn] 读取 pet_skin.json 失败，pet_skin_poly 的皮肤名留空：{e}")


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS pet_skin_poly (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                ID INTEGER NOT NULL,            -- 表内序号
                PetID INTEGER NOT NULL,         -- 精灵 id（皮肤行为 0）
                SkinID INTEGER NOT NULL,        -- 皮肤 id - 1400000（精灵行为 0）
                SkinFullID INTEGER NOT NULL,    -- 皮肤完整 id = 1400000 + skinid（精灵行为 0）
                ObjectType TEXT NOT NULL,       -- pet / skin
                ObjectName TEXT NOT NULL,       -- 精灵名 / 皮肤名
                MonID INTEGER NOT NULL,         -- 所属精灵 id（皮肤取 pet_skin.MonID）
                ReplaceID TEXT NOT NULL,        -- 原始 replaceid 串（';' 分隔）
                ReplaceIDs TEXT NOT NULL,       -- replaceid 拆开后再用 ',' 连接
                FormCount INTEGER NOT NULL,     -- 立绘形态数 = replaceid 个数 + 1
                DisplayIDs TEXT NOT NULL,       -- 全部立绘 id：原立绘 + replaceid
                IconPaths TEXT NOT NULL         -- 全部半身立绘路径（';' 分隔）
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"pet_skin_poly_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            ID = i.get("id", 0)
            PetID = i.get("petid", 0)
            SkinID = i.get("skinid", 0)
            ReplaceID = i.get("replaceid", '') or ''
            ReplaceIDs = [t.strip() for t in str(ReplaceID).split(';') if t.strip()]
            IsSkin = SkinID > 0
            SkinFullID = 1400000 + SkinID if IsSkin else 0
            if IsSkin:
                ObjectType = 'skin'
                                # pet_skin.json 的 ID 是 512 这种；客户端运行时用 1400000 + skinid，两种都试
                info = skin_info.get(SkinID) or skin_info.get(SkinFullID) or {}
                ObjectName = info.get("Name", '')
                MonID = info.get("MonID", 0)
                BaseID = SkinFullID
            else:
                ObjectType = 'pet'
                ObjectName = pet_names.get(PetID, '')
                MonID = PetID
                BaseID = PetID
            DisplayIDs = [str(BaseID)] + ReplaceIDs
            FormCount = len(DisplayIDs)
            IconPaths = ';'.join(
                f"Assets/Art/Ui/assets/pet/half/{x}.jpg" for x in DisplayIDs
            )
            cursor.execute("""
                INSERT INTO pet_skin_poly (ID, PetID, SkinID, SkinFullID, ObjectType, ObjectName, MonID, ReplaceID, ReplaceIDs, FormCount, DisplayIDs, IconPaths)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(ID, PetID, SkinID, SkinFullID, ObjectType, ObjectName, MonID, ReplaceID, ','.join(ReplaceIDs), FormCount, ','.join(DisplayIDs), IconPaths)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_pet_skin_poly()


def db_signIcon_fight():
    with open(data_path / "signIcon_fight.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data.get("root") or []
    if isinstance(root, dict):
        root = root.get("item") or []
    if not isinstance(root, list):
        root = []


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS signIcon_fight (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                Des TEXT NOT NULL,             -- 通用描述
                NumDes TEXT NOT NULL,          -- 数字行前缀（如「当前层数」）
                className TEXT NOT NULL,       -- 老的视图类名，* 表示通用
                dec TEXT NOT NULL,             -- 正式名（弹窗标题）
                frame TEXT NOT NULL,           -- 层数->头像框图号，JSON 数组字符串，如 ["1_1","2_2"]
                id INTEGER NOT NULL,           -- 印记 id（图标 signBuff/{id}.png）
                isShowNum INTEGER NOT NULL,    -- 0 不显示数字 1 显示层数 2 特殊
                showmonster TEXT NOT NULL,     -- 层数->专属精灵，JSON 数组，元素形如 "1_4032_0_1"
                showtime INTEGER NOT NULL,     -- 已废弃
                sort INTEGER NOT NULL,         -- 1 自己 2 队友 3 套装 4 通用 5 敌方 100 折叠icon
                spDes TEXT NOT NULL,           -- 层数->分层描述，JSON 数组，元素形如 "1_文本"
                spicon TEXT NOT NULL,          -- 层数->图标图号，JSON 数组，元素形如 "1_1"
                sptips TEXT NOT NULL,          -- 层数->分层标题，JSON 数组，元素形如 "7_龙胆世无双"
                tips TEXT NOT NULL,            -- Flash 遗留提示文案
                argsType INTEGER NOT NULL DEFAULT 0  -- 2026-12-17 新增字段
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    def _as_json(value):
        # 列表/字典统一存成 JSON 字符串；缺字段写 []
        if value is None:
            return "[]"
        if isinstance(value, (list, dict)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    DB_PATH = str(data_path / f"signIcon_fight_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            cursor.execute("""
                INSERT INTO signIcon_fight (Des, NumDes, className, dec, frame, id, isShowNum, showmonster, showtime, sort, spDes, spicon, sptips, tips, argsType)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(
                    i.get("Des", '') or '',
                    i.get("NumDes", '') or '',
                    i.get("className", '') or '',
                    i.get("dec", '') or '',
                    _as_json(i.get("frame")),
                    i.get("id", 0),
                    i.get("isShowNum", 0),
                    _as_json(i.get("showmonster")),
                    i.get("showtime", 0),
                    i.get("sort", 0),
                    _as_json(i.get("spDes")),
                    _as_json(i.get("spicon")),
                    _as_json(i.get("sptips")),
                    i.get("tips", '') or '',
                    i.get("argsType", 0),
                )
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_signIcon_fight()


def _xhcm_parse_date(value):
    """把 '10/16' 或 '2026/11/27' 拆成 (year|None, month, day)；解析失败返回全 None。"""
    s = str(value or "").strip().replace("-", "/")
    parts = [p for p in s.split("/") if p]
    if not parts or not all(p.isdigit() for p in parts):
        return None, None, None
    if len(parts) == 2:
        return None, int(parts[0]), int(parts[1])
    if len(parts) == 3:
        return int(parts[0]), int(parts[1]), int(parts[2])
    return None, None, None


def _xhcm_cycle_range(shops):
    """由 Openday / Endday / Endtime 推出本期的 (start_date, end_date)，格式 YYYY-MM-DD。"""
    ey, em, ed = _xhcm_parse_date(shops.get("Endtime"))
    if em is None:
        _, em, ed = _xhcm_parse_date(shops.get("Endday"))
    if em is None:
        today = datetime.now()
        ey, em, ed = today.year, today.month, today.day
    _, sm, sd = _xhcm_parse_date(shops.get("Openday"))
    if sm is None:
        return None, None
    # 起始年份取「不晚于结束日期的最近一年」
    sy = ey if (sm, sd) <= (em, ed) else ey - 1
    return f"{sy:04d}-{sm:02d}-{sd:02d}", f"{ey:04d}-{em:02d}-{ed:02d}"


def db_xhcm():
    """把 JackPotShop 的当期数据追加进 generated_files/db/xhcm.db（星河长明商店历史）。

    表结构（一行一期，与 seer-docs/jackpot-timeline.md 同源）：
      jl: id / start_date / end_date / seq_in_period / pet_count / pets
          pets 是 [{"id","price","batch"}] 的 JSON
      yz: id / start_date / end_date / seq_in_period / factor_count / factors
          factors 是 [{"pet_id","item_id","price","batch","qty"}] 的 JSON
    只有「与库里最后一期内容不同」时才追加；同一周期内多次调整用 seq_in_period 递增。
    """
    with open(data_path / "JackPotShop.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    shops = ((data.get("root") or {}).get("BlueChipShops") or {})
    items = shops.get("BulechipShop") or []

    pets, factors = [], []
    for it in items:
        kind = it.get("shopkind")
        pid = it.get("productID") or []
        if kind == 1:
            pets.append({
                "id": pid[0] if len(pid) > 0 else 0,
                "price": it.get("productPrice", 0),
                "batch": it.get("batch", 0),
            })
        elif kind == 5:
            name = it.get("productName") or ""
            qty = None
            if "*" in name:
                _, tail = name.rsplit("*", 1)
                if tail.isdigit():
                    qty = int(tail)
            factors.append({
                "pet_id": pid[1] if len(pid) > 1 else 0,
                "item_id": pid[0] if len(pid) > 0 else 0,
                "price": it.get("productPrice", 0),
                "batch": it.get("batch", 0),
                "qty": qty,
            })

    start_date, end_date = _xhcm_cycle_range(shops)
    if not start_date:
        print("[warn] JackPotShop 缺少 Openday/Endtime，跳过 xhcm.db 更新")
        return

    pets.sort(key=lambda p: (p["id"], p["price"]))
    factors.sort(key=lambda x: (x["pet_id"], x["item_id"]))
    pets_json = json.dumps(pets, ensure_ascii=False)
    factors_json = json.dumps(factors, ensure_ascii=False)

    DB_PATH = str(DB_DIR / "xhcm.db")
    os.makedirs(DB_DIR, exist_ok=True)

    def _sorted_sig(rows, key):
        return json.dumps(sorted(rows, key=key), sort_keys=True, ensure_ascii=False)

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS jl (
        id            INTEGER PRIMARY KEY,
        start_date    TEXT NOT NULL,
        end_date      TEXT NOT NULL,
        seq_in_period INTEGER NOT NULL,
        pet_count     INTEGER NOT NULL,
        pets          TEXT NOT NULL
    )
    """)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS yz (
        id            INTEGER PRIMARY KEY,
        start_date    TEXT NOT NULL,
        end_date      TEXT NOT NULL,
        seq_in_period INTEGER NOT NULL,
        factor_count  INTEGER NOT NULL,
        factors       TEXT NOT NULL
    )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_jl_start ON jl(start_date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_yz_start ON yz(start_date)")

    last_id = cursor.execute("SELECT COALESCE(MAX(id), 0) FROM jl").fetchone()[0]
    last = cursor.execute(
        "SELECT start_date, end_date, seq_in_period, pets FROM jl WHERE id = ?", (last_id,)
    ).fetchone()
    last_factors = cursor.execute(
        "SELECT factors FROM yz WHERE id = ?", (last_id,)
    ).fetchone()

    if last and last_factors:
        same_pets = _sorted_sig(json.loads(last[3]), lambda p: (p.get("id", 0), p.get("price", 0))) == \
            _sorted_sig(pets, lambda p: (p["id"], p["price"]))
        same_factors = _sorted_sig(json.loads(last_factors[0]), lambda x: (x.get("pet_id", 0), x.get("item_id", 0))) == \
            _sorted_sig(factors, lambda x: (x["pet_id"], x["item_id"]))
        if same_pets and same_factors:
            print(f"xhcm.db 已是最新（第 {last_id} 期 {last[0]} → {last[1]}），不新增")
            conn.close()
            return

    seq = 1
    if last and last[0] == start_date and last[1] == end_date:
        seq = last[2] + 1
    new_id = last_id + 1
    cursor.execute(
        "INSERT INTO jl VALUES (?, ?, ?, ?, ?, ?)",
        (new_id, start_date, end_date, seq, len(pets), pets_json),
    )
    cursor.execute(
        "INSERT INTO yz VALUES (?, ?, ?, ?, ?, ?)",
        (new_id, start_date, end_date, seq, len(factors), factors_json),
    )
    conn.commit()
    conn.close()
    print(f"xhcm.db 新增第 {new_id} 期（{start_date} → {end_date}，同期第 {seq} 次）："
          f"精灵 {len(pets)} 只 / 因子 {len(factors)} 条")
db_xhcm()


# ---- history.db（effectIcon / effectInfo / effectDes 的逐版本变更记录） ----
# 口径与 _seer_probe/build_history_db.py 一致：
#   只记录「同一个 id 的同一字段值变了」（value_changed），不收新增 id、不收新增字段（field_added）；
#   每张表只看白名单字段；行按 (version, id) 升序写入。
# 上一版基线存在 history.db 自己的 _snapshot 表里，所以不需要额外的 JSON 文件。
HISTORY_SPEC = {
    "effectIcon": ("analyze", "tips", "kind"),
    "effectInfo": ("analyze", "info", "argsNum"),
    "effectDes": ("kinddes", "desc"),
}


def _history_json_fields(table, field):
    # 同一个字段在两种导出里的写法不同：官方 JSON 是 camelCase，adapt 之后是 snake_case。
    # 基线可能建立在任一种格式上，所以两个键名都要试（否则基线全读成空串 → 下一版整表“变了”）。
    if table == "effectInfo" and field == "argsNum":
        return ("argsNum", "args_num")
    return (field,)


def _history_load_rows(table):
    """读 data_path 下某个表，返回 {id: {字段: 值}}（只取白名单字段）。"""
    with open(data_path / f"{table}.json", "r", encoding="utf-8") as f:
        data = flex_load(f)

    items = None
    root = data.get("root")
    if isinstance(root, list):
        items = root
    elif isinstance(root, dict):
        for key in ("effect", "Effect", "item", "Item"):
            if isinstance(root.get(key), list):
                items = root[key]
                break
        if items is None:
            for value in root.values():
                if isinstance(value, list):
                    items = value
                    break
    if items is None:
        items = data.get("Items") or []

    rows = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        key = item.get("id", item.get("Id"))
        if key is None:
            continue
        row = {}
        for field in HISTORY_SPEC[table]:
            value = None
            for json_key in _history_json_fields(table, field):
                if json_key in item:
                    value = item[json_key]
                    break
            if isinstance(value, list):
                row[field] = list(value)
            elif value is None:
                row[field] = ""
            else:
                row[field] = value
        rows[int(key)] = row
    return rows


def _history_norm(value):
    # 比对用：null / 空串 / "[]" / "{}" / 空列表 / 空字典都算同一状态。
    # 官方 JSON 把空数组写成 null，adapt 之后写成 []，不归一就会天天报假变更。
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False) if value else ""
    if isinstance(value, str):
        if value.strip().lower() in ("", "[]", "{}", "null"):
            return ""
    return value


def _history_encode(value):
    # 入库用：list/dict 转 JSON 文本，bool 转 "0"/"1"，其余原样
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "1" if value else "0"
    return value


def _history_save_snapshot(cursor, current, version):
    for table in HISTORY_SPEC:
        cursor.execute("DELETE FROM _snapshot WHERE table_name = ?", (table,))
        cursor.executemany(
            "INSERT INTO _snapshot (table_name, id, payload) VALUES (?, ?, ?)",
            [(table, rid, json.dumps(row, ensure_ascii=False, sort_keys=True))
             for rid, row in sorted(current[table].items())],
        )
    cursor.execute("DELETE FROM _meta WHERE key = 'version'")
    cursor.execute("INSERT INTO _meta (key, value) VALUES ('version', ?)", (version,))


def _history_snapshot_same(cursor, current):
    """基线内容是否与当前 JSON 完全一致（逐条比 payload 文本）。"""
    stored = {}
    for table, rid, payload in cursor.execute("SELECT table_name, id, payload FROM _snapshot"):
        stored[(table, int(rid))] = payload
    want = {}
    for table in HISTORY_SPEC:
        for rid, row in current[table].items():
            want[(table, rid)] = json.dumps(row, ensure_ascii=False, sort_keys=True)
    return stored == want


def db_history():
    """版本号变化时，把三个表的「值变化」追加进 generated_files/db/history.db。

    表：effectIcon / effectInfo / effectDes，列 version, id, field, "from", "to"；
    内部表：_snapshot（上一版基线）、_meta（上次处理过的 version）。
    """
    DB_PATH = str(DB_DIR / "history.db")
    os.makedirs(DB_DIR, exist_ok=True)

    current = {table: _history_load_rows(table) for table in HISTORY_SPEC}
    version = str(version1)

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    for table in HISTORY_SPEC:
        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            version TEXT NOT NULL,
            id      INTEGER NOT NULL,
            field   TEXT NOT NULL,
            "from"  TEXT,
            "to"    TEXT
        )
        """)
        cursor.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_version_id ON {table}(version, id)")
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS _snapshot (
        table_name TEXT NOT NULL,
        id         INTEGER NOT NULL,
        payload    TEXT NOT NULL,
        PRIMARY KEY (table_name, id)
    )
    """)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS _meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """)

    row = cursor.execute("SELECT value FROM _meta WHERE key = 'version'").fetchone()
    last_version = row[0] if row else ""
    has_snapshot = cursor.execute("SELECT COUNT(*) FROM _snapshot").fetchone()[0] > 0

    if not has_snapshot:
        # 老库（只有历史行、没有基线）或全新库：只记基线，不产生变更行
        _history_save_snapshot(cursor, current, version)
        conn.commit()
        conn.close()
        print(f"history.db 建立基线（版本 {version}）："
              f"{' / '.join(f'{t} {len(current[t])} 条' for t in HISTORY_SPEC)}，未产生变更行")
        return

    if last_version == version:
        # 版本号没变（例如同一次更新的第二次调用）：内容也没变就什么都不写，
        # 否则 SQLite 会因为 DELETE+INSERT 重排页面，让 git 看到一次「改了 0 行」的二进制提交。
        if _history_snapshot_same(cursor, current):
            conn.close()
            print(f"history.db 版本与内容都未变化（{version}），跳过")
            return
        # 版本号没变但内容变了（同版本内补数据）：只刷新基线
        _history_save_snapshot(cursor, current, version)
        conn.commit()
        conn.close()
        print(f"history.db 版本未变化（{version}），只刷新基线")
        return

    total = 0
    for table in HISTORY_SPEC:
        fields = HISTORY_SPEC[table]
        snapshot = {}
        for rid, payload in cursor.execute(
            "SELECT id, payload FROM _snapshot WHERE table_name = ?", (table,)
        ):
            try:
                snapshot[int(rid)] = json.loads(payload)
            except Exception as e:
                print(f"[warn] history.db 基线解析失败（{table} id={rid}）：{e}")
        changed = []
        for rid in sorted(current[table]):
            old = snapshot.get(rid)
            if old is None:
                continue  # 库里没有 = 新增 id，不属于「修改」
            for field in fields:
                old_value = old.get(field)
                new_value = current[table][rid][field]
                if _history_norm(old_value) != _history_norm(new_value):
                    changed.append((rid, field, old_value, new_value))
        for rid, field, old_value, new_value in changed:
            cursor.execute(
                f'INSERT INTO {table} (version, id, field, "from", "to") VALUES (?, ?, ?, ?, ?)',
                (version, rid, field, _history_encode(old_value), _history_encode(new_value)),
            )
        total += len(changed)
        print(f"  history.db {table}: {len(changed)} 处值变化")

    _history_save_snapshot(cursor, current, version)
    conn.commit()
    conn.close()
    print(f"history.db 追加版本 {version}：共 {total} 处值变化")
db_history()
def db_pets():
    with open(data_path / "monsters.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["Monsters"]["Monster"]
    temp = {
        "Atk": 140,
        "CharacterAttrParam": 0,
        "Combo": 0,
        "Def": 110,
        "DefName": "九青",
        "EvolvFlag": 0,
        "EvolvesTo": 0,
        "EvolvingLv": 0,
        "ExtraMoves": {
            "Move": [
            {
                "ID": 36802,
                "LearningLv": 76,
                "Rec": 0,
                "Tag": 0
            }
            ]
        },
        "FreeForbidden": 1,
        "Gender": 2,
        "HP": 165,
        "ID": 4543,
        "LearnableMoves": {
            "Move": [
            {
                "ID": 10047,
                "LearningLv": 1,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 22660,
                "LearningLv": 5,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 14897,
                "LearningLv": 9,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 10313,
                "LearningLv": 13,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 14935,
                "LearningLv": 17,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 36798,
                "LearningLv": 21,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 22662,
                "LearningLv": 25,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 14898,
                "LearningLv": 29,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 22637,
                "LearningLv": 33,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 22053,
                "LearningLv": 37,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 24558,
                "LearningLv": 41,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 36799,
                "LearningLv": 45,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 28411,
                "LearningLv": 49,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 36800,
                "LearningLv": 53,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 28412,
                "LearningLv": 57,
                "Rec": 0,
                "Tag": 0
            },
            {
                "ID": 36801,
                "LearningLv": 61,
                "Rec": 0,
                "Tag": 0
            },
            ]
        },
        "SpAtk": 70,
        "SpDef": 110,
        "Spd": 130,
        "Type": 100,
    }
    root.append(temp)
    with open(data_path / "petbook.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]["Monster"]
    temp = {
      "ID": 4543,
      "DefName": "九青",
      "Type": "圣灵 地面",
      "Height": 162,
      "Weight": 56,
      "Features": "2023年9月巅峰圣战精灵……“有些约定，就是一开始便知道结局，也还是会义无反顾嘛……”九青看着手中的信封，呆呆的注视着望不到边际的北方。",
    }
    root1.append(temp)
    book = []
    for i in root1:
        book.append(i["ID"])
    with open(data_path / "pet_advance.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root2 = data["root"]["Task"]
    with open(data_path / "awakendetail.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root3 = data["root"]["Task"]
    pro = []
    for i in root3:
        race = i["Advances"]["Race"]["NewRace"]
        pro.append([i["Advances"]["MonsterId"], race])
    for i in root2:
        race = i["Advances"]["Race"]["NewRace"]
        pro.append([i["Advances"]["MonsterId"], race])

    # ------------------------------------------------------------------
    # Time 列：记录该精灵最后一次「出现新增」的配置版本号
    #   · 新精灵              -> 本次版本号
    #   · 老精灵新增魂印      -> effectIcon 里新增了新的 Id（魂印 id 就是行 Id，effectId 只是效果共享）
    #   · 老精灵新增技能      -> LearnableMoves/ExtraMoves/SpExtraMoves/ShowExtraMoves 出现新技能 id
    #   · 其他                -> 沿用上一版 pets_*.db 里的 Time
    # Change 列：new(新精灵) / hy(新增魂印) / jn(新增技能)，同版本多个用 / 连接，顺序 new -> hy -> jn
    # 基线：优先读同目录上一版 pets_*.db（含 pets_soul 快照）；没有任何上一版时用
    #       pets_time_seed.json（{id: time}）兜底，保证 CI 第一次升级也有历史值。
    # ------------------------------------------------------------------
    MOVE_KEYS = ('LearnableMoves', 'ExtraMoves', 'SpExtraMoves', 'ShowExtraMoves')

    def _ids_in(node):
        """递归收集任意 JSON 节点里所有带 ID 的技能 id。"""
        found = set()

        def walk(n):
            if isinstance(n, dict):
                raw = n.get('ID')
                if isinstance(raw, int) or (isinstance(raw, str) and raw.strip().lstrip('-').isdigit()):
                    found.add(int(raw))
                for value in n.values():
                    walk(value)
            elif isinstance(n, list):
                for value in n:
                    walk(value)

        walk(node)
        return found

    def _move_ids(entry):
        """从一只精灵的 monsters 条目里收 LearnableMoves/ExtraMoves/SpExtraMoves/ShowExtraMoves 的技能 id。"""
        found = set()
        if not isinstance(entry, dict):
            return found
        for key in MOVE_KEYS:
            if entry.get(key):
                found |= _ids_in(entry[key])
        return found

    move_sig = {}
    for entry in root:
        try:
            move_sig.setdefault(int(entry.get('ID', 0)), set()).update(_move_ids(entry))
        except (TypeError, ValueError):
            continue

    soul_sig = {}
    try:
        with open(data_path / "effectIcon.json", 'r', encoding='utf-8') as f:
            ei_root = ((flex_load(f) or {}).get('root') or {}).get('effect') or []
        for ei in ei_root:
            soul_id = ei.get('Id')
            if soul_id is None:
                continue
            for pid in ei.get('petId') or []:
                soul_sig.setdefault(int(pid), set()).add(int(soul_id))
    except (FileNotFoundError, TypeError, ValueError):
        pass

    seed_time, seed_change = {}, {}
    seed_file = Path(__file__).with_name("pets_time_seed.json")
    if seed_file.exists():
        try:
            seed_raw = json.loads(seed_file.read_text('utf-8'))
            for key, value in seed_raw.items():
                if isinstance(value, (list, tuple)) and len(value) == 2:
                    seed_time[int(key)] = value[0] or ''
                    seed_change[int(key)] = value[1] or ''
                else:
                    seed_time[int(key)] = value or ''
                    seed_change[int(key)] = ''
        except Exception as exc:
            print(f"[warn] pets_time_seed.json 读取失败：{exc}")

    def _load_prev_pets(db_file):
        prev_time, prev_changes, prev_moves, prev_souls, prev_ids = {}, {}, {}, {}, set()
        if not db_file:
            return prev_time, prev_changes, prev_moves, prev_souls, prev_ids
        try:
            pconn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        except sqlite3.Error:
            return prev_time, prev_moves, prev_souls, prev_ids
        try:
            pcur = pconn.cursor()
            cols = {row[1] for row in pcur.execute("PRAGMA table_info(pets)")}
            if not cols:
                return prev_time, prev_changes, prev_moves, prev_souls, prev_ids
            time_col = "Time" if "Time" in cols else "'' AS Time"
            change_col = "Change" if "Change" in cols else "''"
            for pid, ptime, pchange, lm, em, sm, shm in pcur.execute(
                    f"SELECT ID, {time_col}, {change_col}, LearnableMoves, ExtraMoves, SpExtraMoves, ShowExtraMoves FROM pets"):
                pid = int(pid)
                prev_ids.add(pid)
                if ptime:
                    prev_time[pid] = ptime
                if pchange:
                    prev_changes[pid] = pchange
                ids = set()
                for raw in (lm, em, sm, shm):
                    if not raw:
                        continue
                    try:
                        ids |= _ids_in(json.loads(raw))
                    except (TypeError, ValueError):
                        continue
                prev_moves[pid] = ids
            tables = {row[0] for row in pcur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "pets_soul" in tables:
                for pid, souls in pcur.execute("SELECT ID, souls FROM pets_soul"):
                    try:
                        prev_souls[int(pid)] = {int(x) for x in str(souls or '').split(',') if x.strip()}
                    except ValueError:
                        continue
        finally:
            pconn.close()
        return prev_time, prev_changes, prev_moves, prev_souls, prev_ids

    target_db = data_path / f"pets_{version1}.db"
    prev_db = None
    if data_path.exists():
        others = sorted(p for p in data_path.glob("pets_*.db") if p.name != target_db.name)
        if others:
            prev_db = others[-1]
        elif target_db.exists():
            # 同版本重跑：同名 DB 就是上一轮生成的，直接拿它当基线
            # （否则 prev 为空会整表退回 seed，把新精灵的 Time/Change 抹掉）
            prev_db = target_db
    prev_time, prev_changes, prev_moves, prev_souls, prev_ids = _load_prev_pets(prev_db)

    def pet_time_and_change(pet_id):
        """返回 (Time, Change)；Change 为 new / hy / jn 的组合，用 / 连接。"""
        pid = int(pet_id)
        if not prev_ids:
            return seed_time.get(pid, ''), seed_change.get(pid, '')
        if pid not in prev_ids:
            return version1, 'new'
        new_souls = soul_sig.get(pid, set()) - prev_souls.get(pid, set())
        new_moves = move_sig.get(pid, set()) - prev_moves.get(pid, set())
        reasons = []
        if new_souls:
            reasons.append('hy')
        if new_moves:
            reasons.append('jn')
        if reasons:
            return version1, '/'.join(reasons)
        return (prev_time.get(pid) or seed_time.get(pid, ''),
                prev_changes.get(pid) or seed_change.get(pid, ''))

    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS pets (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                isBook INTEGER NOT NULL,  -- 
                ID INTEGER NOT NULL,        -- 
                Name TEXT NOT NULL,  -- 
                Time TEXT NOT NULL DEFAULT '',  -- 最后一次「新精灵 / 新增魂印 / 新增技能」的配置版本号
                Change TEXT NOT NULL DEFAULT '',  -- 本版变化原因：new(新精灵)/hy(新增魂印)/jn(新增技能)，多个用 / 连接
                Type INTEGER NOT NULL,  -- 
                Height TEXT NOT NULL,  -- 
                Weight TEXT NOT NULL,  -- 
                Gender INTEGER NOT NULL,  -- 
                Atk INTEGER NOT NULL,  -- 
                SpAtk INTEGER NOT NULL,  -- 
                Def INTEGER NOT NULL,  -- 
                SpDef INTEGER NOT NULL,  -- 
                Spd INTEGER NOT NULL,  -- 
                HP INTEGER NOT NULL,  -- 
                LearnableMoves TEXT NOT NULL,  -- 
                ExtraMoves TEXT NOT NULL,  -- 
                SpExtraMoves TEXT NOT NULL,  -- 
                ShowExtraMoves TEXT NOT NULL,  -- 
                des TEXT NOT NULL,  -- 
                RealId INTEGER NOT NULL,  -- 
                NewAtk INTEGER,  -- 
                NewSpAtk INTEGER,  -- 
                NewDef INTEGER,  -- 
                NewSpDef INTEGER,  -- 
                NewSpd INTEGER,  -- 
                NewHP INTEGER,  -- 
                PetClass INTEGER  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = data_path / f"pets_{version1}.db"  # 使用相对路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            isBook = 0
            ID = i.get("ID", 0)
            Name = i.get("DefName", '')
            try:
                Time, Change = pet_time_and_change(ID)
            except (TypeError, ValueError):
                Time, Change = '', ''
            Type = i.get("Type", 0)
            Height = ''
            Weight = ''
            Gender = i.get("Gender", 0)
            Atk = i.get("Atk", 0)
            SpAtk = i.get("SpAtk", 0)
            Def = i.get("Def", 0)
            SpDef = i.get("SpDef", 0)
            Spd = i.get("Spd", 0)
            HP = i.get("HP", 0)
            LearnableMoves = json_text(i.get("LearnableMoves") or {}, style="pascal")
            ExtraMoves = json_text(i.get("ExtraMoves") or {}, style="pascal")
            SpExtraMoves = json_text(i.get("SpExtraMoves") or {}, style="pascal")
            ShowExtraMoves = json_text(i.get("ShowExtraMoves") or {}, style="pascal")
            des = ''
            RealId = i.get("RealId", 0)
            if ID in book:
                ind = book.index(ID)
                isBook = 1
                Height = str(root1[ind].get("Height", 0))
                Weight = str(root1[ind].get("Weight", 0))
                des = root1[ind].get("Features", '')
            PetClass = i.get("PetClass", 0)
            flag = False
            for j in pro:
                if j[0] == ID:
                    NewAtk = j[1][1]
                    NewSpAtk = j[1][3]
                    NewDef = j[1][2]
                    NewSpDef = j[1][4]
                    NewSpd = j[1][5]
                    NewHP = j[1][0]
                    cursor.execute("""
                        INSERT INTO pets (isBook, ID, Name, Time, Change, Type, Height, Weight, Gender, Atk, SpAtk, Def, SpDef, Spd, HP, LearnableMoves, ExtraMoves, SpExtraMoves, ShowExtraMoves, des, RealId, NewAtk, NewSpAtk, NewDef, NewSpDef, NewSpd, NewHP, PetClass)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,(isBook, ID, Name, Time, Change, Type, Height, Weight, Gender, Atk, SpAtk, Def, SpDef, Spd, HP, LearnableMoves, ExtraMoves, SpExtraMoves, ShowExtraMoves, des, RealId, NewAtk, NewSpAtk, NewDef, NewSpDef, NewSpd, NewHP, PetClass)
                    )
                    flag = True
                    break
            if flag:
                continue
            cursor.execute("""
                INSERT INTO pets (isBook, ID, Name, Time, Change, Type, Height, Weight, Gender, Atk, SpAtk, Def, SpDef, Spd, HP, LearnableMoves, ExtraMoves, SpExtraMoves, ShowExtraMoves, des, RealId, PetClass)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,(isBook, ID, Name, Time, Change, Type, Height, Weight, Gender, Atk, SpAtk, Def, SpDef, Spd, HP, LearnableMoves, ExtraMoves, SpExtraMoves, ShowExtraMoves, des, RealId, PetClass)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()

    # 记录本版魂印 id 快照，下一版据此判断「新增魂印」
    try:
        cursor.execute("CREATE TABLE IF NOT EXISTS pets_soul (ID INTEGER PRIMARY KEY, souls TEXT NOT NULL)")
        for pet_id, soul_ids in soul_sig.items():
            cursor.execute(
                "INSERT OR REPLACE INTO pets_soul (ID, souls) VALUES (?, ?)",
                (int(pet_id), ','.join(str(x) for x in sorted(soul_ids))),
            )
        conn.commit()
    except sqlite3.Error as exc:
        print(f"[warn] pets_soul 写入失败：{exc}")

db_pets()

def db_rich_text_tree():
    with open(data_path / "rich_text_tree.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS rich_text_tree (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                id INTEGER NOT NULL,        -- 
                pve INTEGER NOT NULL,  -- 
                text TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"rich_text_tree_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            id = i.get('id', 0)
            pve = i.get('pve', 0)
            text = json_text(i.get('text', []))
            cursor.execute("""
                INSERT INTO rich_text_tree (id, pve, text)
                VALUES (?, ?, ?)
                """, (id, pve, text)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_rich_text_tree()
def db_skill_effect():
    with open(data_path / "skill_effect.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["data"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS skill_effect (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                Bosseffective INTEGER NOT NULL,        -- 
                argsNum INTEGER NOT NULL,  -- 
                formattingAdjustment TEXT NOT NULL,        -- 
                id INTEGER NOT NULL,  -- 
                ifTextItalic TEXT NOT NULL,        -- 
                info TEXT NOT NULL,  -- 
                isif INTEGER NOT NULL,        -- 
                tagA TEXT NOT NULL,  -- 
                tagAboss INTEGER NOT NULL,        -- 
                tagB TEXT NOT NULL,  -- 
                tagBboss INTEGER NOT NULL,        -- 
                tagC TEXT NOT NULL,  -- 
                tagCboss INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"skill_effect_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            Bosseffective = i.get("Bosseffective", 0)
            argsNum = i.get("argsNum", 0)
            formattingAdjustment = i.get("formattingAdjustment", "")
            id = i.get("id", 0)
            ifTextItalic = i.get("ifTextItalic", "")
            info = i.get("info", "")
            isif = i.get("isif", 0)
            tagA = i.get("tagA", "")
            tagAboss = i.get("tagAboss", 0)
            tagB = i.get("tagB", "")
            tagBboss = i.get("tagBboss", 0)
            tagC = i.get("tagC", "")
            tagCboss = i.get("tagCboss", 0)
            cursor.execute("""
                INSERT INTO skill_effect (Bosseffective, argsNum, formattingAdjustment, id, ifTextItalic, info, isif, tagA, tagAboss, tagB, tagBboss, tagC, tagCboss)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (Bosseffective, argsNum, formattingAdjustment, id, ifTextItalic, info, isif, tagA, tagAboss, tagB, tagBboss, tagC, tagCboss)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_skill_effect()
def db_skillTypes():
    with open(data_path / "skillTypes.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS skillTypes (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                att TEXT NOT NULL,        -- 
                cn TEXT NOT NULL,        -- 
                en TEXT NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                is_dou INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"skillTypes_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            att = i.get("att", "")
            cn = i.get("cn", "")
            en = json_text(i.get("en", []))
            id = i.get("id", 0)
            is_dou = i.get("is_dou", 0)
            cursor.execute("""
                INSERT INTO skillTypes (att, cn, en, id, is_dou)
                VALUES (?, ?, ?, ?, ?)
                """, (att, cn, en, id, is_dou)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_skillTypes()
def db_stone():
    with open(data_path / "move_stones.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS stone (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                accuracy INTEGER NOT NULL,        -- 
                id INTEGER NOT NULL,        -- 
                max_pp INTEGER NOT NULL,        -- 
                move_effect TEXT NOT NULL,        -- 
                name TEXT NOT NULL,        -- 
                power INTEGER NOT NULL,        -- 
                type INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"stone_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            accuracy = i.get("accuracy", 0)
            id = i.get("id", 0)
            max_pp = i.get("max_pp", 0)
            move_effect = json_text(i.get("move_effect", []))
            name = i.get("name", "")
            power = i.get("power", 0)
            type = i.get("type", 0)
            cursor.execute("""
                INSERT INTO stone (accuracy, id, max_pp, move_effect, name, power, type)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (accuracy, id, max_pp, move_effect, name, power, type)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_stone()
def db_te_xing():
    with open(data_path / "new_se.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS te_xing (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                AdditionNum INTEGER NOT NULL,        -- 
                AdditionType INTEGER NOT NULL,        -- 
                Args TEXT NOT NULL,        -- 
                Des TEXT NOT NULL,        -- 
                Desc TEXT NOT NULL,        -- 
                Eid INTEGER NOT NULL,        -- 
                Idx INTEGER NOT NULL,        -- 
                Intro TEXT NOT NULL,        -- 
                ItemId INTEGER NOT NULL,        -- 
                StarLevel INTEGER NOT NULL,        -- 
                Stat INTEGER NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"te_xing_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            AdditionNum = i.get("AdditionNum", 0)
            AdditionType = i.get("AdditionType", 0)
            Args = i.get("Args", "")
            Des = i.get("Des", "")
            Desc = i.get("Desc", "")
            Eid = i.get("Eid", 0)
            Idx = i.get("Idx", 0)
            Intro = i.get("Intro", "")
            ItemId = i.get("ItemId", 0)
            StarLevel = i.get("StarLevel", 0)
            Stat = i.get("Stat", 0)
            cursor.execute("""
                INSERT INTO te_xing (AdditionNum, AdditionType, Args, Des, Desc, Eid, Idx, Intro, ItemId, StarLevel, Stat)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (AdditionNum, AdditionType, Args, Des, Desc, Eid, Idx, Intro, ItemId, StarLevel, Stat)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_te_xing()
def db_time():
    with open(data_path / "Activity_TimeUpdateConfig.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS time (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                beginning TEXT NOT NULL,  -- 
                ending TEXT NOT NULL,  -- 
                id INTEGER NOT NULL,        -- 
                name TEXT NOT NULL,  -- 
                parameters1 INTEGER NOT NULL,        -- 
                parameters2 INTEGER NOT NULL,  -- 
                parameters3 INTEGER NOT NULL,        -- 
                parameters4 INTEGER NOT NULL,        -- 
                parametersDesc TEXT NOT NULL  -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"time_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root:
        try:
            beginning = i.get('beginning', 0)
            ending = i.get('ending', 0)
            id = i.get('id', 0)
            name = i.get('name', "")
            parameters1 = i.get('parameters1', 0)
            parameters2 = i.get('parameters2', 0)
            parameters3 = i.get('parameters3', 0)
            parameters4 = i.get('parameters4', 0)
            parametersDesc = i.get('parametersDesc', "")
            cursor.execute("""
                INSERT INTO time (beginning, ending, id, name, parameters1, parameters2, parameters3, parameters4, parametersDesc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (beginning, ending, id, name, parameters1, parameters2, parameters3, parameters4, parametersDesc)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_time()
def db_yin_zi():
    with open(data_path / "new_super_design.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]
    with open(data_path / "Fragment.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root2 = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS yin_zi (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                monster_id INTEGER NOT NULL,        -- 
                needmon INTEGER NOT NULL,        -- 
                reward_item INTEGER NOT NULL,        -- 
                consume_pet INTEGER NOT NULL,        -- 
                reward_icon INTEGER NOT NULL,        -- 
                consume_icon INTEGER NOT NULL,        -- 
                reward_move INTEGER NOT NULL,        -- 
                consume_move INTEGER NOT NULL,        -- 
                reward_mintmark INTEGER NOT NULL,        -- 
                consume_mintmark INTEGER NOT NULL,        -- 
                rarity INTEGER NOT NULL,        -- 
                pet_limit INTEGER NOT NULL,        -- 
                a1 INTEGER NOT NULL,        -- 
                a2 INTEGER NOT NULL,        -- 
                rule TEXT NOT NULL,        -- 
                easy_battle TEXT NOT NULL,        -- 
                normal_battle TEXT NOT NULL,        -- 
                hard_battle TEXT NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"yin_zi_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    def _pick(d: dict, *keys, default=None):
        for k in keys:
            if isinstance(d, dict) and k in d and d[k] is not None:
                return d[k]
        return default

    def _as_dict(v):
        return v if isinstance(v, dict) else {}

    for j in root2:
        if not isinstance(j, dict):
            continue
        try:
            reward_item = _pick(j, "ID", "id", default=0)
            consume_pet = _pick(j, "PetConsume", "petConsume", default=0)
            reward_icon = _pick(j, "effectId", "EffectId", default=0)
            consume_icon = _pick(j, "NewseConsume", "newseConsume", default=0)
            reward_move = _pick(j, "MoveID", "moveID", "MoveId", default=0)
            consume_move = _pick(j, "MovesConsume", "movesConsume", default=0)
            rarity = _pick(j, "Rarity", "rarity", default=0)
            pet_limit = _pick(j, "PetLimit", "petLimit", default=0)
            monster_id = _pick(j, "MonsterID", "monsterID", "MonsterId", default=0)
            needmon = 0
            reward_mintmark = 0
            consume_mintmark = 0
            a1 = 0
            a2 = 0
            rule = ""
            easy_battle = ""
            normal_battle = ""
            hard_battle = ""
            for i in root1:
                if not isinstance(i, dict):
                    continue
                # 官方：Reward.ItemID；bytes 兜底：reward.item_id
                reward = _as_dict(_pick(i, "Reward", "reward", default={}))
                item_id = _pick(reward, "ItemID", "item_id", "ItemId", default=None)
                if item_id != reward_item:
                    continue
                configure = _as_dict(_pick(i, "Configure", "configure", default={}))
                achievement = _as_dict(_pick(i, "Achievement", "achievement", default={}))
                rules = _as_dict(_pick(i, "Rules", "rules", default={}))
                needmon = _pick(configure, "needmon", "Needmon", default=0)
                reward_mintmark = _pick(
                    reward, "MintMarkID", "mint_mark_id", "MintMarkId", default=0
                )
                consume_mintmark = _pick(
                    configure,
                    "Exchange_mintmark",
                    "exchange_mintmark",
                    "ExchangeMintmark",
                    default=0,
                )
                a1 = _pick(achievement, "BranchID", "branch_id", "BranchId", default=0)
                a2 = _pick(achievement, "RuleID", "rule_id", "RuleId", default=0)
                rule = json_text(_pick(rules, "Rule", "rule", default=[]))
                easy_battle = json_text(_pick(i, "EasyBattle", "easy_battle", default={}))
                normal_battle = json_text(_pick(i, "NormalBattle", "normal_battle", default={}))
                hard_battle = json_text(_pick(i, "HardBattle", "hard_battle", default={}))
                break
            cursor.execute("""
                INSERT INTO yin_zi (monster_id, needmon, reward_item, consume_pet, reward_mintmark, consume_mintmark, reward_icon, consume_icon, reward_move, consume_move, rarity, pet_limit, a1, a2, rule, easy_battle, normal_battle, hard_battle)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (monster_id, needmon, reward_item, consume_pet, reward_mintmark, consume_mintmark, reward_icon, consume_icon, reward_move, consume_move, rarity, pet_limit, a1, a2, rule, easy_battle, normal_battle, hard_battle)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{j}")
    conn.commit()
db_yin_zi()
def db_pvp():
    with open(data_path / "pvp_ban.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root1 = data["root"]
    with open(data_path / "pvp_ban_expert.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root2 = data["root"]
    with open(data_path / "pvpCostMode_cost.json", 'r', encoding='utf-8') as f:
        data = flex_load(f)
    root3 = data["root"]


    def create_scheme_database(db_path):
        # 确保数据库所在目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

        try:
            # 连接数据库（文件不存在则自动创建）
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            create_table_sql = """
            CREATE TABLE IF NOT EXISTS pvp (
                dbid INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,  -- 
                pet TEXT NOT NULL,  -- 
                time TEXT NOT NULL        -- 
            );
            """
            cursor.execute(create_table_sql)
            conn.commit()

            print(f"✅ 数据库创建成功：{db_path}")

        except sqlite3.Error as e:
            print(f"❌ 数据库创建失败：{e}")
        finally:
            # 确保连接关闭
            if conn:
                conn.close()

    DB_PATH = str(data_path / f"pvp_{version1}.db")  # CI 输出路径

    try:
        os.remove(DB_PATH)
    except:
        pass

    create_scheme_database(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 设置为字典格式
    cursor = conn.cursor()

    for i in root1:
        try:
            id = i.get('quantity') or 0
            name = f"ban_{id}"
            pet = json_text(i.get('name') or [])
            time = ''
            cursor.execute("""
                INSERT INTO pvp (name, pet, time)
                VALUES (?, ?, ?)
                """, (name, pet, time)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root2:
        try:
            id = i.get('quantity') or 0
            name = f"expert_{id}"
            pet = json_text([int(p) for p in i.get("name").split(';') if p.strip()] if i.get("name") else [])
            time = ''
            cursor.execute("""
                INSERT INTO pvp (name, pet, time)
                VALUES (?, ?, ?)
                """, (name, pet, time)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    for i in root3:
        try:
            id = i.get('cost') or 0
            name = f"cost_{id}"
            pet = json_text([int(p) for p in i.get("pet").split(';') if p.strip()] if i.get("pet") else [])
            time = i.get('time') or ''
            cursor.execute("""
                INSERT INTO pvp (name, pet, time)
                VALUES (?, ?, ?)
                """, (name, pet, time)
            )
        except Exception as e:
            print(f"❌ 插入数据失败：{e}，数据内容：{i}")
    conn.commit()
db_pvp()





with open(data_path/f'version1.txt', "w", encoding="utf-8") as file:
    file.write(version1)
with open(data_path/f'version1_{version1}.txt', "w", encoding="utf-8") as file:
    file.write(version1)
with open(data_path/f'version2.txt', "w", encoding="utf-8") as file:
    file.write(version2)
with open(data_path/f'version2_{version2}.txt', "w", encoding="utf-8") as file:
    file.write(version2)
print("数据更新完成！", version1, version2)
