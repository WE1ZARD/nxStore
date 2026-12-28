#!/usr/bin/env python3
"""
用法:
  python3 gen_manifest.py [--dir DIR] [--config-dirs config] [--dry-run]
"""

import argparse
import fnmatch
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import zipfile

try:
    from PIL import Image
except ImportError:
    Image = None  # 缺 Pillow 时图标原样移动并警告

ENTRY_FIELDS = ("category", "subcategory", "subcategory_cn", "title", "description",
                "author", "version", "crc32", "quark_url", "github_url",
                "app_url", "custom_dir", "uninstall_dir", "check_init", "require_reboot",
                "disable_uninstall", "notify", "hasIcon")

# 这些字段为空时不写入 repo.json
OPTIONAL_FIELDS = ("subcategory", "subcategory_cn", "quark_url", "github_url",
                   "app_url", "custom_dir", "uninstall_dir", "notify")

# 非 zip 原始文件自动打包: 小写扩展名 -> zip 内安装路径 ({name} 为包名占位符)
# 打包出的 zips/{name}.zip 走与手打 zip 完全相同的 manifest 管线
RAW_ENTRY_MAP = {
    ".nro": "switch/{name}/{name}.nro",
    ".ovl": "switch/.overlays/{name}.ovl",
    ".bin": "bootloader/payloads/{name}.bin",  # 单文件 payload (如 modchip-toolbox)
}

# direct_url 直链可自动拉取的资产类型
DIRECT_FETCH_EXTS = (".zip",) + tuple(RAW_ENTRY_MAP)

# 已停用的 app_url 拉取源主机: 归档不可用, 不再拉取, 保留本地归档与元数据
APP_URL_SKIP_HOSTS = {"download.nswiki.cn"}

# .nro 统一安装到 switch/{name}/ 下; 仅 hbmenu.nro 保留在根目录
# (AIO/sphaira 等引导器依赖根目录的 hbmenu.nro)。
NRO_INSTALL_ROOT = "switch"
NRO_ROOT_KEEP = {"hbmenu.nro"}


def is_empty(v) -> bool:
    """None / 空串 / 纯空白视为空值."""
    return v is None or not str(v).strip()


def read_if_exists(path: str):
    """读取文件文本; 不存在或不可读返回 None."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def read_info_json_version(path: str) -> str:
    """读取 info.json 的 version; 文件缺失/损坏/非字符串一律返回空串."""
    try:
        with open(path, encoding="utf-8") as source:
            info = json.load(source)
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(info, dict):
        return ""
    version = info.get("version")
    return version.strip() if isinstance(version, str) else ""


def file_crc32(path: str):
    """Return an 8-digit lowercase IEEE CRC32, or None when unreadable."""
    crc = 0
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                crc = zlib.crc32(chunk, crc)
    except OSError:
        return None
    return "%08x" % (crc & 0xFFFFFFFF)


def has_install_payload(root: str, name: str) -> bool:
    """upload/ 或 zips/ 下是否存在 name 的安装包 (zip / nro / ovl)."""
    for sub in ("upload", "zips"):
        d = os.path.join(root, sub)
        for ext in (".zip",) + tuple(RAW_ENTRY_MAP):
            if os.path.isfile(os.path.join(d, name + ext)):
                return True
    return False


def package_has_icon(root: str, name: str) -> bool:
    """packages/{name}/icon{ICON_EXT} 是否存在."""
    return os.path.isfile(os.path.join(root, "packages", name, "icon" + ICON_EXT))


def reconcile_has_icon(root: str, entries) -> bool:
    """校正所有条目的 hasIcon, 覆盖没有 upload json 的条目."""
    repo_changed = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not name:
            continue
        has_icon = package_has_icon(root, name)
        if entry.get("hasIcon") is not has_icon:
            entry["hasIcon"] = has_icon
            repo_changed = True
            print("repo.json: 更新条目 %s (hasIcon=%s)" % (name, str(has_icon).lower()))
    return repo_changed


def externally_hosted(data) -> bool:
    """条目是否无需 nxStore 托管归档;目前仅 Quark 分享链接属于此类。"""
    return not is_empty(data.get("quark_url"))


GITHUB_API = "https://api.github.com"
GITHUB_WEB_BASE = "https://github.com"
GITLAB_WEB_BASE = "https://gitlab.com"
GITLAB_WEB_HOSTS = {"gitlab.com", "www.gitlab.com"}
HTTP_UA = "wizbox-nxstore-gen-manifest/1.0"
# release 刚建好时资产可能尚未上传完或尚未在 API 可见: 此时查到的是一个资产
# 为空的 release。按这些间隔退避重查, 避免把「资产还没出现」当成「不存在」。
GITHUB_ASSET_RETRY_DELAYS = (5, 20, 45)
GITHUB_TOKEN_ENV_NAMES = ("GH_TOKEN",)
GITHUB_TOKEN_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "gh_token.txt")
GITHUB_AUTH_HOSTS = {"api.github.com", "github.com", "www.github.com"}
GITHUB_ASSET_CACHE_REL = os.path.join(".github", "github-asset-cache.json")
APP_ETAG_CACHE_REL = os.path.join(".github", "app-etag-cache.json")


def is_github_base(web_base) -> bool:
    """站点根是否为 github.com (决定 API 端点与 token 用法)."""
    return (web_base or "").rstrip("/").lower() in (
        GITHUB_WEB_BASE, "http://github.com")


def is_gitlab_base(web_base) -> bool:
    """站点根是否为 gitlab.com (决定 API v4 端点)."""
    host = urllib.parse.urlsplit((web_base or "").strip()).hostname or ""
    return host.lower() in GITLAB_WEB_HOSTS


def release_api_base(web_base) -> str:
    """release API 根: GitHub 走 api.github.com, 其余 (Gitea/Forgejo) 走 /api/v1."""
    if is_github_base(web_base):
        return GITHUB_API
    return (web_base or GITHUB_WEB_BASE).rstrip("/") + "/api/v1"


def load_github_asset_cache(root: str):
    """Load generator-private GitHub asset identities."""
    path = os.path.join(root, GITHUB_ASSET_CACHE_REL)
    try:
        with open(path, encoding="utf-8") as source:
            doc = json.load(source)
    except OSError:
        return {"packages": {}}
    except json.JSONDecodeError:
        print("警告: %s 无法解析, 重建" % path, file=sys.stderr)
        return {"packages": {}}

    raw_packages = doc.get("packages") if isinstance(doc, dict) else None
    if not isinstance(raw_packages, dict):
        return {"packages": {}}
    packages = {}
    for name, identity in raw_packages.items():
        if not isinstance(name, str) or not isinstance(identity, dict):
            continue
        version = identity.get("version")
        asset_id = identity.get("asset_id")
        if (isinstance(version, str) and version
                and isinstance(asset_id, int) and not isinstance(asset_id, bool)):
            packages[name] = {"version": version, "asset_id": asset_id}
    return {"packages": packages}


def migrate_info_asset_ids(root: str, cache, dry_run: bool) -> bool:
    """Move legacy github_asset_id values out of client-facing info.json files."""
    changed = False
    packages_dir = os.path.join(root, "packages")
    if not os.path.isdir(packages_dir):
        return False
    for name in sorted(os.listdir(packages_dir)):
        info_path = os.path.join(packages_dir, name, "info.json")
        try:
            with open(info_path, encoding="utf-8") as source:
                info = json.load(source)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(info, dict) or "github_asset_id" not in info:
            continue
        asset_id = info.pop("github_asset_id")
        version = info.get("version")
        if (isinstance(version, str) and version
                and isinstance(asset_id, int) and not isinstance(asset_id, bool)
                and name not in cache["packages"]):
            cache["packages"][name] = {"version": version, "asset_id": asset_id}
            changed = True
        print("github cache: 迁移 %s 的 asset id" % name)
        if not dry_run:
            tmp = info_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as output:
                json.dump(info, output, ensure_ascii=False)
            os.replace(tmp, info_path)
    return changed


def write_github_asset_cache(root: str, cache) -> None:
    """Atomically persist generator-private GitHub asset identities."""
    path = os.path.join(root, GITHUB_ASSET_CACHE_REL)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    canonical = {"packages": dict(sorted(cache["packages"].items()))}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as output:
        json.dump(canonical, output, ensure_ascii=False, indent=4)
        output.write("\n")
    os.replace(tmp, path)


def load_app_etag_cache(root: str):
    """Load generator-private app_url ETags (name -> {url, etag})."""
    path = os.path.join(root, APP_ETAG_CACHE_REL)
    try:
        with open(path, encoding="utf-8") as source:
            doc = json.load(source)
    except OSError:
        return {}
    except json.JSONDecodeError:
        print("警告: %s 无法解析, 重建" % path, file=sys.stderr)
        return {}
    if not isinstance(doc, dict):
        return {}
    cache = {}
    for name, entry in doc.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        url = entry.get("url")
        etag = entry.get("etag")
        if isinstance(url, str) and isinstance(etag, str) and etag:
            cache[name] = {"url": url, "etag": etag}
    return cache


def write_app_etag_cache(root: str, cache) -> None:
    """Atomically persist generator-private app_url ETags."""
    path = os.path.join(root, APP_ETAG_CACHE_REL)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as output:
        json.dump(dict(sorted(cache.items())), output, ensure_ascii=False, indent=4)
        output.write("\n")
    os.replace(tmp, path)


def github_auth_token():
    """优先读取环境变量,本地运行时回退到仓库根目录 gh_token.txt。"""
    for env_name in GITHUB_TOKEN_ENV_NAMES:
        token = os.environ.get(env_name, "").strip()
        if token:
            return token
    try:
        with open(GITHUB_TOKEN_FILE, encoding="utf-8") as token_file:
            token = token_file.read().strip()
    except OSError:
        return None
    return token or None


def github_request(url: str, accept=None):
    """构造 GitHub 请求, 仅向 HTTPS GitHub 主机附加认证头."""
    parsed = urllib.parse.urlsplit(url)
    headers = {"User-Agent": HTTP_UA}
    token = github_auth_token()
    if (token and parsed.scheme == "https"
            and parsed.hostname and parsed.hostname.lower() in GITHUB_AUTH_HOSTS):
        headers["Authorization"] = "Bearer " + token
    if accept:
        headers["Accept"] = accept
    return urllib.request.Request(url, headers=headers)


def github_auth_hint() -> str:
    """认证缺失时返回不泄露凭据的配置提示."""
    if github_auth_token():
        return ""
    return "；私有仓库请配置 GH_TOKEN"


def gitlab_repo_of(parsed):
    """解析 GitLab 仓库/release 地址为 (kind, target, pin, web_base).

    项目路径保留子组 (group/sub/repo), 忽略 `/-/...` 路由及 `.git` 后缀;
    钉定 tag 来自 `/-/releases/<tag>` (含其下 /downloads/... 路径)."""
    parts = [p for p in parsed.path.split("/") if p]
    web_base = "%s://%s" % (parsed.scheme, parsed.netloc)
    if "-" in parts:
        marker = parts.index("-")
        project, route = parts[:marker], parts[marker + 1:]
    else:
        project, route = parts, []
    if len(project) < 2:
        return None
    if project[-1].lower().endswith(".git"):
        project[-1] = project[-1][:-4]
    if not project[-1]:
        return None
    pin = None
    if len(route) >= 2 and route[0] == "releases" and route[1]:
        pin = route[1]
    return ("repo", "/".join(project), pin, web_base)


def github_repo_of(data):
    """解析 github_url (兼容 github 字段别名) 为 (kind, target, pin, web_base):
    ('direct', 资产直链, tag, None) / ('repo', owner/repo, 钉定tag或None, 站点根) / None.

    支持 github.com、GitLab (gitlab.com) 与 Gitea/Forgejo 实例 (如
    git.nextendo.network) 的 release 地址/资产直链, 资产按包名 {name} 匹配;
    github_url 为 true 时按 {author}/{name} 推导 GitHub 仓库, 仅当包名与
    仓库名相同时可用 (如 SaltyNX)."""
    v = data.get("github_url")
    if is_empty(v) and data.get("github") is True:
        v = True  # 别名: github: true == github_url: true
    if isinstance(v, str) and v.strip():
        s = v.strip()
        if s.lower().startswith("http"):
            if "/releases/download/" in s:
                m = re.search(r"/releases/download/([^/]+)/", s)
                return ("direct", s, m.group(1) if m else None, None)
            s = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
            parsed = urllib.parse.urlsplit(s)
            parts = [p for p in parsed.path.split("/") if p]
            web_base = "%s://%s" % (parsed.scheme, parsed.netloc)
            if (parsed.scheme in ("http", "https") and parsed.hostname
                    and is_gitlab_base(web_base)):
                return gitlab_repo_of(parsed)
            if (parsed.scheme in ("http", "https") and parsed.hostname
                    and len(parts) >= 2):
                pin = None
                if len(parts) >= 5 and parts[2] == "releases" and parts[3] == "tag":
                    pin = parts[4]
                return ("repo", "%s/%s" % (parts[0], parts[1]), pin,
                        "%s://%s" % (parsed.scheme, parsed.netloc))
            return None
        parts = s.split("/")
        if len(parts) == 2 and parts[0] and parts[1]:
            return ("repo", "%s/%s" % (parts[0], parts[1]), None, GITHUB_WEB_BASE)
        return None
    if v is True:
        author = data.get("author", "")
        name = data.get("name", "")
        if not is_empty(author) and not is_empty(name):
            return ("repo", "%s/%s" % (str(author).strip(), str(name).strip()), None,
                    GITHUB_WEB_BASE)
    return None


# 多平台 release: 同一包名的桌面/移动端构建与 Switch 版共存
# (如 switch-frame-tap 同时发 macos-arm64.zip / windows-viewer.zip / switch.zip)。
# 资产顺序由 API 决定, 不区分平台就会选中桌面版。
OTHER_PLATFORM_RE = re.compile(
    r"(?:^|[-_.])(?:android|appimage|flatpak|ios|linux|macos|osx|windows"
    r"|win32|win64|wgt)(?:[-_.]|$)")


def _prefer_switch_assets(assets):
    """无其它平台标记的资产排前面 (稳定排序, 保留 API 原有顺序)."""
    def rank(asset):
        return 1 if OTHER_PLATFORM_RE.search(asset.get("name", "").lower()) else 0
    return sorted(assets, key=rank)


def github_pick_asset(assets, name, pattern=None, strict=False):
    """在 release 资产里挑最匹配的一个 (返回 asset dict 或 None).

    优先级: github_asset 显式模式 (fnmatch) > 精确 {name}{ext} >
    前缀 {name}-/{name}_ (忽略 -/_ 差异) > 前缀 {name} > 该扩展名任意资产.
    这样即使 release 里有多个 zip (分平台/源码包等), 也能稳定选中包名的那个.
    同级候选中优先不含其它平台标记 (macos/windows/linux/android...) 的资产,
    避免多平台 release 按 API 顺序选中桌面版.
    strict=True 时不接受「该扩展名任意资产」兜底, 用于在多应用共仓库时判断
    某个 release 是否属于本包."""
    if pattern:
        cand = [a for a in assets
                if fnmatch.fnmatchcase(a.get("name", "").lower(), pattern.lower())]
        if cand:
            return cand[0]
    for ext in (".bin", ".nro", ".ovl", ".zip"):
        # 上游常把项目名从 A-B 改成 A_B (如 Warmboot_Extractor-1.1.0.zip),
        # 名称比较统一忽略 -/_ 差异, 否则新版 release 会被判成不属于本包.
        low = name.lower().replace("_", "-")
        exact = [a for a in assets
                 if a.get("name", "").lower().replace("_", "-") == low + ext]
        if exact:
            return exact[0]
        pref = [a for a in assets
                if a.get("name", "").lower().endswith(ext)
                and a.get("name", "").lower().replace("_", "-").startswith(low + "-")]
        if not pref:
            pref = [a for a in assets
                    if a.get("name", "").lower().endswith(ext)
                    and a.get("name", "").lower().startswith(name.lower())]
        if pref:
            return _prefer_switch_assets(pref)[0]
        if strict:
            continue
        fallback = [a for a in assets if a.get("name", "").lower().endswith(ext)]
        if fallback:
            return _prefer_switch_assets(fallback)[0]
    return None


def _files_equal(a: str, b: str) -> bool:
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                ca, cb = fa.read(65536), fb.read(65536)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def _zip_entry_equal(zip_path: str, entry: str, file_path: str) -> bool:
    """zips/{name}.zip 内已有条目且内容与待写入文件一致 (幂等判断)."""
    try:
        with zipfile.ZipFile(zip_path) as zf, open(file_path, "rb") as fp:
            return zf.read(entry) == fp.read()
    except (OSError, zipfile.BadZipFile, KeyError):
        return False


def github_version_of(tag, name=None):
    """release tag -> 版本号: 去掉常见前缀 (v/V/ver./release-) 和项目名前缀.

    项目名常带在 tag 里 (SwitchTVBox-v0.4.45 / tikzen-v1.0.5), 客户端只比较
    版本号本身, 前缀会破坏版本比较; 这里统一剥掉 `{name}-v` / `{name}_v`
    (name 已知时连 `{name}-1.2.3` 这种不带 v 的也剥掉)。
    不带 `v` 的前缀 (如 dvr-patches 的 fw-23.0.1) 保持原样, 避免误伤语义版本。
    空则返回 None."""
    s = str(tag or "").strip()
    if name:
        stripped = re.sub(r"^%s[-_]v?" % re.escape(name), "", s, flags=re.IGNORECASE)
        s = stripped
    while True:
        stripped = re.sub(r"^(?:v|V|ver\.?|release[-_])", "", s)
        if stripped == s:
            break
        s = stripped
    m = re.match(r"^[A-Za-z][A-Za-z0-9._-]*[-_][vV](?=\d)", s)
    if m:
        s = s[m.end():]
    return s or None


def compare_versions(a, b):
    """数值段感知的版本比较 (与 WIZBOX CompareVersions 一致): 返回 -1/0/1."""
    i = j = 0
    while i < len(a) or j < len(b):
        adot = a.find('.', i)
        bdot = b.find('.', j)
        sa = a[i:] if adot == -1 else a[i:adot]
        sb = b[j:] if bdot == -1 else b[j:bdot]
        na, nb = sa.isdigit(), sb.isdigit()
        if na and nb:
            cmp_ = (int(sa) > int(sb)) - (int(sa) < int(sb))
        else:
            cmp_ = (sa > sb) - (sa < sb)
        if cmp_:
            return cmp_
        if adot == -1 and bdot == -1:
            return 0
        if adot == -1:
            return -1
        if bdot == -1:
            return 1
        i = adot + 1
        j = bdot + 1
    return 0


def _gitlab_link_asset(link):
    """GitLab release link -> (name, url, id); 无下载地址返回 None."""
    url = link.get("direct_asset_url") or link.get("url")
    if not url:
        return None
    name = link.get("name") or urllib.parse.unquote(
        urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    return (name, url, link.get("id"))


def _gitlab_release(rel):
    """GitLab release -> (tag, [(name, url, id), ...], notes)."""
    assets = rel.get("assets")
    links = assets.get("links") if isinstance(assets, dict) else None
    out = []
    for link in links if isinstance(links, list) else []:
        if not isinstance(link, dict):
            continue
        asset = _gitlab_link_asset(link)
        if asset is not None:
            out.append(asset)
    return (rel.get("tag_name", ""), out, rel.get("description") or "")


def gitlab_latest_assets(repo, pin=None, name=None, pattern=None,
                         web_base=GITLAB_WEB_BASE):
    """查询 GitLab release (API v4) 的 (tag, 资产列表, notes). 失败返回 None."""
    api_base = (web_base or GITLAB_WEB_BASE).rstrip("/") + "/api/v4"
    project = urllib.parse.quote(repo, safe="")
    if pin:
        api_url = "%s/projects/%s/releases/%s" % (
            api_base, project, urllib.parse.quote(pin, safe=""))
    else:
        api_url = "%s/projects/%s/releases?per_page=30" % (api_base, project)
    try:
        req = github_request(api_url)
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)
    except Exception:
        print("gitlab %s: release 查询失败 (API 或网络): %s" % (repo, api_base),
              file=sys.stderr)
        return None
    if pin:
        if isinstance(data, list):
            rel = next((item for item in data if isinstance(item, dict)
                        and item.get("tag_name") == pin), None)
            if rel is None and data and isinstance(data[0], dict):
                rel = data[0]
        elif isinstance(data, dict):
            rel = data
        else:
            rel = None
        if rel is None:
            print("gitlab %s: 未找到 release %s" % (repo, pin), file=sys.stderr)
            return None
        return _gitlab_release(rel)
    if not isinstance(data, list) or not data:
        print("gitlab %s: 仓库没有 release" % repo, file=sys.stderr)
        return None
    releases = [_gitlab_release(item) for item in data if isinstance(item, dict)]
    if not releases:
        print("gitlab %s: 仓库没有 release" % repo, file=sys.stderr)
        return None
    rel = releases[0]
    # 最新一条资产为空 = 可能还在上传, 保留原 release 让上层退避重查
    if name and rel[1]:
        for candidate in releases:
            if github_pick_asset(
                    [{"name": n} for n, _, _ in candidate[1]],
                    name, pattern, strict=True):
                rel = candidate
                break
    return rel


def github_latest_assets(repo, pin=None, name=None, pattern=None,
                         web_base=GITHUB_WEB_BASE):
    """查询 release 的 (tag, 资产列表 [(name, url, id), ...], notes).

    pin 钉定指定 tag; 否则取最新发布 — 注意: GitHub 的 /releases/latest 端点
    排除预发布版, 这里改用完整 release 列表 (含预发布, 不含草稿).
    多应用共用一个仓库时, 「最新」按包名筛选: 取最新一条含有 {name} 匹配资产的
    release (strict 匹配, 不接受同扩展名兜底); 最新一条资产为空时仍返回它,
    交给 github_release_asset 的退避重查等待资产上传.
    web_base 非 github.com 时走 Gitea/Forgejo 的 /api/v1 端点; gitlab.com 走
    GitLab 的 /api/v4 端点.
    GitHub 优先 API; 遇限流/失败时回落 HTML (不消耗 API 配额, 但拿不到更新内容,
    notes 返回 None). 完全失败返回 None。"""
    if is_gitlab_base(web_base):
        return gitlab_latest_assets(repo, pin, name, pattern, web_base)
    api_base = release_api_base(web_base)
    is_github = is_github_base(web_base)
    if pin:
        api_url = "%s/repos/%s/releases/tags/%s" % (api_base, repo, urllib.parse.quote(pin))
    else:
        # GitHub 用 per_page, Gitea/Forgejo 用 limit (默认只回 10 条)
        api_url = "%s/repos/%s/releases?%s" % (
            api_base, repo, "per_page=30" if is_github else "limit=30")
    try:
        req = github_request(api_url, "application/vnd.github+json" if is_github else None)
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)
        if pin:
            rel = data
        else:
            if not isinstance(data, list) or not data:
                print("github %s: 仓库没有 release" % repo, file=sys.stderr)
                return None
            rel = data[0]
            # 最新一条资产为空 = 可能还在上传, 保留原 release 让上层退避重查
            if name and rel.get("assets"):
                for candidate in data:
                    if github_pick_asset(
                            [{"name": a["name"]} for a in candidate.get("assets", [])],
                            name, pattern, strict=True):
                        rel = candidate
                        break
        return (rel.get("tag_name", ""),
                [(a["name"], a["browser_download_url"], a.get("id"))
                 for a in rel.get("assets", [])],
                rel.get("body") or "")
    except Exception:
        pass
    if not is_github:
        print("github %s: release 查询失败 (API 或网络): %s" % (repo, api_base),
              file=sys.stderr)
        return None
    try:
        if pin:
            tags = [pin]
        else:
            # releases 页按最新排序, 含预发布; 收集第一页的 tag
            req = github_request("https://github.com/%s/releases" % repo)
            with urllib.request.urlopen(req, timeout=60) as r:
                html = r.read().decode("utf-8", "replace")
            tags = []
            for m in re.finditer(r'href="/%s/releases/tag/([^"]+)"' % re.escape(repo), html):
                tag = urllib.parse.unquote(m.group(1))
                if tag not in tags:
                    tags.append(tag)
            if not tags:
                print("github %s: releases 页未找到任何 release" % repo, file=sys.stderr)
                return None
        first = None
        for tag in tags[:10]:
            req = github_request(
                "https://github.com/%s/releases/expanded_assets/%s"
                % (repo, urllib.parse.quote(tag)))
            with urllib.request.urlopen(req, timeout=60) as r:
                html = r.read().decode("utf-8", "replace")
            pat = re.compile(r'href="/[^"/]+/[^"/]+/releases/download/%s/([^"]+)"'
                             % re.escape(tag))
            out = []
            for m in pat.finditer(html):
                raw = m.group(1)
                out.append((raw, "https://github.com/%s/releases/download/%s/%s"
                            % (repo, urllib.parse.quote(tag), urllib.parse.quote(raw)), None))
            result = (tag, out, None)
            if first is None:
                first = result
            if name and github_pick_asset([{"name": n} for n, _, _ in out],
                                          name, pattern, strict=True):
                return result
        return first
    except Exception as e:
        print("github %s: release 查询失败 (API 限流或网络): %s%s" %
              (repo, e, github_auth_hint()), file=sys.stderr)
        return None


def github_release_asset(repo, pin, name, pattern=None, web_base=GITHUB_WEB_BASE):
    """查询 release 并挑出可下载资产, 返回 (tag, asset, notes) / (tag, None, notes) / None.

    release 刚创建时资产可能还没上传完, 或已上传但 API 尚未可见 —— 此时拿到的是
    一个资产为空的 release。按 GITHUB_ASSET_RETRY_DELAYS 退避重查, 避免把
    「资产还没出现」误判成「不存在」(2026-09-23 WIZBOX/nextendo 即因此被判
    failed, 进而把 info.json 的版本清空)。资产存在但都不匹配时不重试:
    那是真的没有可用资产, 需要人工补 github_asset。"""
    tag = None
    notes = None
    for delay in GITHUB_ASSET_RETRY_DELAYS + (None,):
        latest = github_latest_assets(repo, pin, name, pattern, web_base)
        if latest is not None:
            tag, assets, notes = latest
            asset = github_pick_asset(
                [{"name": n, "browser_download_url": u, "id": a_id}
                 for n, u, a_id in assets],
                name, pattern)
            if asset is not None:
                return (tag, asset, notes)
            if assets:
                return (tag, None, notes)
        if delay is None:
            break
        print("github %s: release 资产尚未可见, %ds 后重试" % (name, delay),
              file=sys.stderr)
        time.sleep(delay)
    return None if tag is None else (tag, None, notes)


def fetch_github_package(root: str, name: str, data, dry_run: bool, cached_identity=None):
    """github_url 托管包自动拉取最新 release 资产.

    .zip 资产 -> zips/{name}.zip; .bin/.nro/.ovl 资产 -> upload/{name}{ext},
    由首遍 RAW_ENTRY_MAP 打包管线统一处理.
    返回 (status, version, asset_id, notes): status 为 'ok' / 'up-to-date' / 'failed';
    version 为 release tag 归一化版本, asset_id 用于识别同 tag 下被替换的资产,
    notes 为该 release 的更新内容 (拿不到时为 None)。"""
    resolved = github_repo_of(data)
    if resolved is None:
        print("github %s: 无法解析 github_url (需 true 按 author/name 推导, 或 owner/repo / 仓库页 / 资产直链)"
              % name, file=sys.stderr)
        return ("failed", None, None, None)

    kind, target, pin, web_base = resolved
    version = None
    asset_id = None
    notes = None
    if kind == "direct":
        asset_name = target.rsplit("/", 1)[-1]
        version = github_version_of(pin, name)
    else:
        release = github_release_asset(target, pin, name, data.get("github_asset"),
                                       web_base)
        if release is None:
            if not isinstance(data.get("github_url"), str):
                print("github %s: 提示 — 包名与仓库名(%s)不同时 author/name 推导会失败; "
                      "请把 github_url 填成 release 地址" % (name, target), file=sys.stderr)
            return ("failed", None, None, None)
        tag, asset, notes = release
        version = github_version_of(tag, name)
        if asset is None:
            print("github %s: release 无匹配资产 (.bin/.nro/.ovl/.zip)" % name,
                  file=sys.stderr)
            return ("failed", None, None, None)
        asset_name = asset["name"]
        asset_id = asset.get("id")
        repo_name = target
        target = asset["browser_download_url"]

    ext = os.path.splitext(asset_name)[1].lower()
    if ext not in RAW_ENTRY_MAP and ext != ".zip":
        print("github %s: 资产扩展名 %s 不受支持 (仅 %s / .zip)"
              % (name, ext, "/".join(RAW_ENTRY_MAP)), file=sys.stderr)
        return ("failed", None, None, None)

    zips_dir = os.path.join(root, "zips")
    upload_dir = os.path.join(root, "upload")
    if dry_run:
        print("github %s: 将拉取 %s (dry-run)" % (name, target))
        return ("ok", version, asset_id, notes)

    # GitHub release 资产可在 tag 不变时被删除并重新上传。asset id 是具体资产
    # 实例的身份；只有私有缓存中的 tag 与 asset id 都不变时才复用本地归档。
    if version and asset_id is not None and isinstance(cached_identity, dict):
        if (cached_identity.get("version") == version
                and cached_identity.get("asset_id") == asset_id
                and os.path.isfile(os.path.join(zips_dir, name + ".zip"))):
            return ("up-to-date", version, asset_id, notes)

    tmp = os.path.join(upload_dir, ".github-%s.download" % name)
    try:
        download_url = target
        accept = None
        if asset_id and github_auth_token() and is_github_base(web_base):
            # 私有仓库: github.com 的 /releases/download 端点不接受 fine-grained token,
            # 改走 API 资产端点 (需要 Contents 读取权限)
            download_url = "%s/repos/%s/releases/assets/%s" % (GITHUB_API, repo_name, asset_id)
            accept = "application/octet-stream"
        req = github_request(download_url, accept)
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
    except Exception as e:
        print("github %s: 下载失败 (%s)%s" % (name, e, github_auth_hint()),
              file=sys.stderr)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return ("failed", None, None, None)

    if ext == ".zip":
        dst = os.path.join(zips_dir, name + ".zip")
        if os.path.isfile(dst) and _files_equal(tmp, dst):
            os.remove(tmp)
            return ("up-to-date", version, asset_id, notes)
        os.makedirs(zips_dir, exist_ok=True)
        os.replace(tmp, dst)
        print("github %s: %s -> zips/%s.zip" % (name, asset_name, name))
        return ("ok", version, asset_id, notes)

    entry = safe_rel(RAW_ENTRY_MAP[ext].format(name=name))
    src = os.path.join(upload_dir, name + ext)
    zip_path = os.path.join(zips_dir, name + ".zip")
    if os.path.isfile(zip_path) and _zip_entry_equal(zip_path, entry, tmp):
        os.remove(tmp)
        return ("up-to-date", version, asset_id, notes)
    if os.path.isfile(zip_path):
        os.remove(zip_path)  # 内容有变: 移除旧 zip, 让首遍按新文件重新打包
    os.replace(tmp, src)
    print("github %s: %s -> upload/%s%s" % (name, asset_name, name, ext))
    return ("ok", version, asset_id, notes)


def direct_json_field(url: str, key_path: str, name: str):
    """读取版本接口 JSON 的指定字段 (key_path 以 . 分隔, 如 data.versionText)."""
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": HTTP_UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            doc = json.load(r)
    except Exception as e:
        print("direct %s: 版本接口读取失败 (%s)" % (name, e), file=sys.stderr)
        return None
    cur = doc
    for part in key_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            print("direct %s: 版本接口缺少字段 %s" % (name, key_path), file=sys.stderr)
            return None
        cur = cur[part]
    if isinstance(cur, bool) or not isinstance(cur, (str, int, float)):
        return None
    return str(cur).strip() or None


def download_asset_ext(headers, url: str):
    """从 Content-Disposition / URL 推断直链资产扩展名; 认不出返回 None."""
    cd = headers.get("Content-Disposition") or ""
    m = re.search(r"filename\*?=(?:UTF-8''|\")?([^\";]+)", cd, re.I)
    if m:
        ext = os.path.splitext(m.group(1).strip().strip('"'))[1].lower()
        if ext in DIRECT_FETCH_EXTS:
            return ext
    ext = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower()
    return ext if ext in DIRECT_FETCH_EXTS else None


def sniff_asset_ext(path: str):
    """按文件头识别类型: zip (PK) / nro (偏移 0x10 的 NRO0) / ovl (NSO0)."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return None
    if head[:4] == b"PK\x03\x04":
        return ".zip"
    if len(head) >= 20 and head[16:20] == b"NRO0":
        return ".nro"
    if head[:4] == b"NSO0":
        return ".ovl"
    return None


def zip_info_version(path: str) -> str:
    """读取 zip 内 info.json 的 version; 缺失/损坏返回空串."""
    try:
        with zipfile.ZipFile(path) as zf:
            if "info.json" not in zf.namelist():
                return ""
            info = json.loads(zf.read("info.json"))
    except (OSError, zipfile.BadZipFile, json.JSONDecodeError):
        return ""
    version = info.get("version") if isinstance(info, dict) else None
    return version.strip() if isinstance(version, str) else ""


def fetch_direct_package(root: str, name: str, data, dry_run: bool):
    """direct_url 直链自动拉取 (单文件 nro/ovl/bin 或 zip).

    单文件与 github_url 资产同一管线: 内容变化时移除旧 zips/{name}.zip,
    落到 upload/{name}{ext} 交给首遍重新打包; zip 则剔除第三方元数据后
    直接写 zips/{name}.zip。版本优先取 version_url + version_key,
    其次 zip 内 info.json, 最后 upload json 的 version。
    返回 (status, version): status 为 'ok' / 'up-to-date' / 'failed'。
    """
    url = str(data.get("direct_url", "")).strip()
    version = None
    if not is_empty(data.get("version_url")):
        key = str(data.get("version_key") or "version").strip() or "version"
        raw = direct_json_field(str(data["version_url"]).strip(), key, name)
        if raw:
            version = github_version_of(raw, name)

    if dry_run:
        print("direct %s: 将拉取 %s (dry-run, 版本 %s)"
              % (name, url, version or "未知"))
        return ("ok", version)

    tmp = os.path.join(root, "upload", ".direct-%s.download" % name)
    ext = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            ext = download_asset_ext(r.headers, url)
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
    except Exception as e:
        print("direct %s: 下载失败 (%s)" % (name, e), file=sys.stderr)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return ("failed", version)

    ext = ext or sniff_asset_ext(tmp)
    if ext not in DIRECT_FETCH_EXTS:
        print("direct %s: 无法识别资产类型 (仅支持 %s)"
              % (name, "/".join(DIRECT_FETCH_EXTS)), file=sys.stderr)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return ("failed", version)

    if ext == ".zip" and version is None:
        inner = zip_info_version(tmp)
        if inner:
            version = github_version_of(inner, name)
    if version is None and not is_empty(data.get("version")):
        version = github_version_of(data["version"], name)

    zips_dir = os.path.join(root, "zips")
    zip_path = os.path.join(zips_dir, name + ".zip")
    if ext == ".zip":
        repacked = tmp + ".repack"
        try:
            _repack_zip_skip_meta(tmp, repacked)
        except (OSError, zipfile.BadZipFile) as e:
            print("direct %s: 无法解析 zip (%s)" % (name, e), file=sys.stderr)
            for p in (tmp, repacked):
                try:
                    os.remove(p)
                except OSError:
                    pass
            return ("failed", version)
        try:
            os.remove(tmp)
        except OSError:
            pass
        if os.path.isfile(zip_path) and _files_equal(repacked, zip_path):
            os.remove(repacked)
            return ("up-to-date", version)
        os.makedirs(zips_dir, exist_ok=True)
        os.replace(repacked, zip_path)
        print("direct %s: zip -> zips/%s.zip (版本 %s)" % (name, name, version or "未知"))
        return ("ok", version)

    entry = safe_rel(RAW_ENTRY_MAP[ext].format(name=name))
    if entry is None:
        print("direct %s: 非法安装路径" % name, file=sys.stderr)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return ("failed", version)
    if os.path.isfile(zip_path) and _zip_entry_equal(zip_path, entry, tmp):
        os.remove(tmp)
        return ("up-to-date", version)
    if os.path.isfile(zip_path):
        os.remove(zip_path)  # 内容有变: 移除旧 zip, 让首遍按新文件重新打包
    os.replace(tmp, os.path.join(root, "upload", name + ext))
    print("direct %s: %s -> upload/%s%s (版本 %s)"
          % (name, url, name, ext, version or "未知"))
    return ("ok", version)


def update_release_changelog(root: str, name: str, notes, dry_run: bool) -> bool:
    """把 release 更新内容写入 packages/{name}/changelog.md (内容无变化则跳过).

    notes 为 None (HTML 回落拿不到正文) 或空正文时保留现有文件, 绝不用空内容覆盖;
    行尾统一为 LF, 写入方式与其余产出一致 (临时文件 + 原子替换)。"""
    if notes is None:
        print("changelog %s: 未取得 release notes (API 回落), 保留现有 changelog.md" % name,
              file=sys.stderr)
        return False
    content = str(notes).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not content:
        print("changelog %s: release notes 为空, 保留现有 changelog.md" % name, file=sys.stderr)
        return False
    content += "\n"
    path = os.path.join(root, "packages", name, "changelog.md")
    if read_if_exists(path) == content:
        return False
    if dry_run:
        print("changelog %s: [dry-run] -> %s" % (name, os.path.relpath(path, root)))
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp, path)
    print("changelog %s: release notes -> %s" % (name, os.path.relpath(path, root)))
    return True


def check_repo_payloads(root: str, repo) -> bool:
    """校验发布目录.

    纯 Quark 条目 (无本地归档) 允许省略 ZIP/CRC32, 但必须有 custom_dir/
    uninstall_dir; quark_url 与本地归档共存时按镜像处理, 归档仍须通过
    CRC32 与 manifest 校验, 不要求 custom_dir (客户端按归档内路径解压)。
    """
    errors = []
    for e in repo.get("packages", []):
        name = e.get("name")
        if not name:
            continue
        # direct_url 只是 upload json 的入库拉取来源; 写进目录会让客户端绕过
        # zips/{name}.zip 去下载直链, 而 crc32 是对归档计算的, 直链一旦换版本
        # 或换了容器 (单文件 nro vs zip) 就必然校验失败。
        if "direct_url" in e:
            errors.append("%s: repo.json 不应包含 direct_url (客户端将绕过归档导致 crc32 校验失败)" % name)
        zip_path = os.path.join(root, "zips", name + ".zip")
        if not is_empty(e.get("quark_url")) and not os.path.isfile(zip_path):
            if is_empty(e.get("custom_dir")) or is_empty(e.get("uninstall_dir")):
                errors.append("%s: 纯 quark 托管缺少 custom_dir/uninstall_dir" % name)
            continue
        if not os.path.isfile(zip_path):
            errors.append("%s: nxStore 托管条目缺少 zips/%s.zip" % (name, name))
            continue
        expected_crc = file_crc32(zip_path)
        actual_crc = str(e.get("crc32", "")).lower()
        if expected_crc is None:
            errors.append("%s: 无法读取 zips/%s.zip 计算 crc32" % (name, name))
        elif actual_crc != expected_crc:
            errors.append("%s: repo.json crc32 与 zips/%s.zip 不一致" % (name, name))
        manifest_error = check_manifest_matches_zip(root, name, zip_path)
        if manifest_error:
            errors.append(manifest_error)
    if errors:
        for error in errors:
            print("错误: %s" % error, file=sys.stderr)
        return False
    return True


def check_manifest_matches_zip(root: str, name: str, zip_path: str):
    """校验 manifest.install 的每条路径都能在 zip 中逐字命中; 返回错误描述或 None.

    客户端把 manifest 路径当 zip 条目名查找 (WIZBOX zipExtractEntries), 名字不同
    即整包安装失败 —— 归档条目名与 manifest 必须同坐标系 (见 canonical_entry_name)。
    这是发布前的最后一道闸。
    """
    manifest_path = os.path.join(root, "packages", name, "manifest.install")
    text = read_if_exists(manifest_path)
    if text is None:
        return "%s: 缺少 packages/%s/manifest.install" % (name, name)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
    except (OSError, zipfile.BadZipFile) as e:
        return "%s: 无法读取 zips/%s.zip (%s)" % (name, name, e)
    missing = []
    for line in text.splitlines():
        line = line.strip()
        if len(line) < 2 or line[0] not in "EUG":
            continue
        path = line[1:]
        if path.startswith(":"):
            path = path[1:]
        path = path.strip()
        if path and path not in names:
            missing.append(path)
    if missing:
        shown = ", ".join(missing[:5])
        if len(missing) > 5:
            shown += " 等 %d 项" % len(missing)
        return "%s: manifest 路径在 zips/%s.zip 中不存在 (%s)" % (name, name, shown)
    return None


def safe_rel(raw: str):
    """归一化为合法相对路径; 非法返回 None."""
    p = raw.replace("\\", "/")
    while p.startswith("/"):
        p = p[1:]
    if not p:
        return None
    if ":" in p or "//" in p:
        return None
    if p == ".." or p.startswith("../") or "/../" in p or p.endswith("/.."):
        return None
    return p


def classify(rel: str, g_dirs) -> str:
    # .template 后缀的是模板文件, 应原样上传而非视为生成文件
    if rel.lower().endswith(".template"):
        return "U"
    return "G" if rel.split("/", 1)[0] in g_dirs else "U"


ICON_MAX_SIDE = 128  # 图标最长边上限 (px)
ICON_EXT = ".avif"  # 图标统一输出格式
ICON_QUALITY = 90
# 上传图片允许的输入扩展名 (转换前格式不做要求, 输出统一为 AVIF)
ICON_SOURCE_EXTS = (".jpg", ".jpeg", ".png", ".avif")

# manifest.install 不记录这些说明文件 (LICENSE / COPYRIGHT / README 及其扩展名)
MANIFEST_SKIP_STEMS = {"license", "copyright", "readme"}
# 第三方 zip 自带的元数据文件，非安装内容
MANIFEST_SKIP_NAMES = {"info.json", "manifest.install"}


def convert_icon(src: str, dst: str) -> bool:
    """将 src 转成 avif 写入 dst (最长边 <=128px), 返回是否发生缩放."""
    Image.init()  # 加载插件, 否则 Image.SAVE 里还没有 AVIF
    if "AVIF" not in Image.SAVE:
        raise RuntimeError("Pillow 缺少 AVIF 写入支持, 请升级到 >= 11.3")
    with Image.open(src) as im:
        im.load()  # 提前解码, 损坏文件在此抛 OSError
        resized = max(im.size) > ICON_MAX_SIDE
        if resized:
            im.thumbnail((ICON_MAX_SIDE, ICON_MAX_SIDE), Image.LANCZOS)
        im.convert("RGB").save(dst, "AVIF", quality=ICON_QUALITY)
        return resized


def build_single_file_zip(zip_path: str, entry_rel: str, src: str) -> None:
    """把单个原始文件打包成单条目 zip (供 manifest 管线统一处理).

    调用方负责写 .tmp 再 os.replace, 与其余产出一致.
    """
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(src, entry_rel)


def canonical_entry_name(raw: str):
    """zip 条目名归一化为与 manifest.install 同坐标系的相对路径; 目录/非法名返回空串.

    客户端把 manifest 里的路径当作 zip 条目名逐字查找 (WIZBOX zipExtractEntries),
    所以归档条目名必须和 manifest 同一坐标系: 去前导 '/', 反斜杠转正斜杠。
    第三方归档常见 "/switch/..." 这种绝对路径写法, 不归一化会导致整包 "找不到
    条目" 而安装失败 (EdiZon_online 即此例)。
    """
    if raw.endswith("/"):
        return ""
    return safe_rel(raw) or ""


def nro_needs_relocation(entry: str) -> bool:
    """条目是否需要在入库时移到 switch/ 下 (根目录 hbmenu.nro 除外)."""
    if not entry.lower().endswith(".nro"):
        return False
    if entry.startswith(NRO_INSTALL_ROOT + "/"):
        return False
    return entry.rsplit("/", 1)[-1].lower() not in NRO_ROOT_KEEP


def nro_install_target(pkg_name: str, entry: str) -> str:
    """switch/ 之外的 .nro -> switch/{pkg}/{pkg}.nro (剥掉版本后缀).

    release 资产常把版本写进文件名 (SwitchTVBox-0.4.45.nro), 客户端按包名
    目录组织 homebrew, 这里统一为 switch/{name}/{name}.nro。
    """
    stem = entry.rsplit("/", 1)[-1][:-4]
    stem = re.sub(r"[-_ ]v?\d[\w.+-]*$", "", stem) or stem
    if stem.lower() == pkg_name.lower():
        stem = pkg_name
    return "%s/%s/%s.nro" % (NRO_INSTALL_ROOT, pkg_name, stem)


def _zip_info_for(info, name: str):
    """按新条目名复制 ZipInfo, 保留压缩方式/时间戳/权限位."""
    new_info = zipfile.ZipInfo(name, info.date_time)
    if info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        new_info.compress_type = info.compress_type
    else:
        new_info.compress_type = zipfile.ZIP_DEFLATED
    new_info.external_attr = info.external_attr
    new_info.internal_attr = info.internal_attr
    new_info.create_system = info.create_system
    return new_info


def _rewrite_zip_canonical(src: str, dst: str, renames=None) -> None:
    """重写 zip: 应用条目改名 (含 nro 重定位), 其余归一化, 目录条目去前导 '/',
    非法条目丢弃."""
    mapping = dict(renames or ())
    seen = set()
    with zipfile.ZipFile(src) as zf_src, \
         zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf_dst:
        for info in zf_src.infolist():
            raw = info.filename
            if info.is_dir() or raw.endswith("/"):
                name = raw.replace("\\", "/").lstrip("/")
                if not name:
                    continue
                if not name.endswith("/"):
                    name += "/"
                if name in seen:
                    continue
                seen.add(name)
                dir_info = _zip_info_for(info, name)
                dir_info.compress_type = zipfile.ZIP_STORED
                dir_info.external_attr |= 0x10
                zf_dst.writestr(dir_info, b"")
                continue
            name = mapping[raw] if raw in mapping else canonical_entry_name(raw)
            if not name or name in seen:
                continue
            seen.add(name)
            zf_dst.writestr(_zip_info_for(info, name), zf_src.read(raw))


def zip_entries_to_normalize(zf, pkg_name=None):
    """返回需要改名的 (旧条目名, 新条目名) 列表; 已规范则返回空列表.

    两件事: 条目名归一化 (与 manifest 同坐标系) + switch/ 之外的 .nro
    重定位到 switch/{pkg}/{pkg}.nro。pkg_name 为空时只做归一化。
    """
    entries = []
    for info in zf.infolist():
        if info.is_dir() or info.filename.endswith("/"):
            continue
        entries.append((info.filename, canonical_entry_name(info.filename)))

    relocations = {}
    if pkg_name:
        candidates = [canonical for _, canonical in entries
                      if canonical and nro_needs_relocation(canonical)]
        occupied = {canonical for _, canonical in entries
                    if canonical and canonical not in candidates}
        for canonical in candidates:
            if len(candidates) == 1:
                # 单个散落的 nro 就是该包的主程序: 统一成 switch/{pkg}/{pkg}.nro
                target = "%s/%s/%s.nro" % (NRO_INSTALL_ROOT, pkg_name, pkg_name)
            else:
                target = nro_install_target(pkg_name, canonical)
            if target in occupied:
                # 目标已被占用: 退回保留原文件名, 仍然放进包名目录
                target = "%s/%s/%s" % (NRO_INSTALL_ROOT, pkg_name,
                                       canonical.rsplit("/", 1)[-1])
            if target in occupied:
                continue  # 无法安全重定位, 保持原路径
            occupied.add(target)
            relocations[canonical] = target

    renames = []
    for raw, canonical in entries:
        final = relocations.get(canonical, canonical)
        if final != raw:
            renames.append((raw, final))
    return renames


def normalize_zip_entries(root: str, dry_run: bool) -> None:
    """扫描 zips/*.zip, 把条目名归一化到 manifest 同一坐标系.

    手工 zip、app_url 第三方归档、GitHub release 资产都可能带前导 '/' 或反斜杠
    条目名; 客户端按 manifest 路径逐字匹配条目名, 未归一化的归档会安装失败。
    这里统一在入库前改写, 已是规范名的归档原样保留 (幂等)。
    """
    zips_dir = os.path.join(root, "zips")
    if not os.path.isdir(zips_dir):
        return
    for zip_name in sorted(os.listdir(zips_dir)):
        if not zip_name.lower().endswith(".zip"):
            continue
        zip_path = os.path.join(zips_dir, zip_name)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                renames = zip_entries_to_normalize(zf, zip_name[:-4])
        except (OSError, zipfile.BadZipFile) as e:
            print("跳过(无法读取): %s (%s)" % (zip_name, e), file=sys.stderr)
            continue
        if not renames:
            continue
        for old, new in renames:
            print("zip %s: 条目名归一化 %s -> %s"
                  % (zip_name, old, new or "(丢弃: 非法路径)"))
        if dry_run:
            print("  [dry-run] 重写 %s" % os.path.relpath(zip_path, root))
            continue
        tmp = zip_path + ".tmp"
        _rewrite_zip_canonical(zip_path, tmp, renames)
        os.replace(tmp, zip_path)


def _repack_zip_skip_meta(src: str, dst: str) -> None:
    """剔除 src zip 中的元数据文件并归一化条目名后写入 dst zip.

    过滤规则与 process_manifest 保持一致, 使用 MANIFEST_SKIP_STEMS 和
    MANIFEST_SKIP_NAMES 两组集合。目录条目跳过不写入。
    条目名走与 manifest 相同的 canonical_entry_name 归一化, 否则客户端按
    manifest 路径逐字查找会命中不到条目。
    """
    seen = set()
    with zipfile.ZipFile(src) as zf_src, \
         zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf_dst:
        for info in zf_src.infolist():
            name = canonical_entry_name(info.filename)
            if not name or name in seen:
                continue
            basename = os.path.basename(name)
            stem = os.path.splitext(basename)[0].lower()
            if stem in MANIFEST_SKIP_STEMS:
                continue
            if basename.lower() in MANIFEST_SKIP_NAMES:
                continue
            seen.add(name)
            zf_dst.writestr(_zip_info_for(info, name), zf_src.read(info.filename))


def reconcile_removed_packages(root: str, entries, active_names, dry_run: bool) -> bool:
    """删除不再有 upload/{name}.json 的派生产物和索引条目."""
    repo_changed = False
    packages_dir = os.path.join(root, "packages")
    if os.path.isdir(packages_dir):
        for name in sorted(os.listdir(packages_dir)):
            package_path = os.path.join(packages_dir, name)
            if name in active_names or not os.path.isdir(package_path):
                continue
            print("remove package %s" % os.path.relpath(package_path, root))
            if not dry_run:
                if os.path.islink(package_path):
                    os.unlink(package_path)
                else:
                    shutil.rmtree(package_path)

    zips_dir = os.path.join(root, "zips")
    if os.path.isdir(zips_dir):
        for zip_name in sorted(os.listdir(zips_dir)):
            if not zip_name.lower().endswith(".zip"):
                continue
            name = zip_name[:-4]
            zip_path = os.path.join(zips_dir, zip_name)
            if name in active_names or not os.path.isfile(zip_path):
                continue
            print("remove zip %s" % os.path.relpath(zip_path, root))
            if not dry_run:
                os.remove(zip_path)

    kept_entries = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if name and name not in active_names:
            print("repo.json: 移除已删除条目 %s" % name)
            repo_changed = True
            continue
        kept_entries.append(entry)
    if repo_changed:
        entries[:] = kept_entries
    return repo_changed


def process_manifest(root: str, g_dirs, dry_run: bool, active_names=None) -> None:
    zips_dir = os.path.join(root, "zips")
    if not os.path.isdir(zips_dir):
        return

    for zip_name in sorted(os.listdir(zips_dir)):
        if not zip_name.lower().endswith(".zip"):
            continue
        zip_path = os.path.join(zips_dir, zip_name)
        pkg_name = zip_name[:-4]
        if active_names is not None and pkg_name not in active_names:
            continue

        try:
            zf = zipfile.ZipFile(zip_path)
        except zipfile.BadZipFile:
            print("跳过(损坏): %s" % zip_name, file=sys.stderr)
            continue

        lines, skipped, docs_skipped = [], [], 0
        for info in zf.infolist():
            if info.is_dir() or info.filename.endswith("/"):
                continue
            rel = safe_rel(info.filename)
            if rel is None:
                skipped.append(info.filename)
                continue
            if os.path.splitext(os.path.basename(rel))[0].lower() in MANIFEST_SKIP_STEMS:
                docs_skipped += 1
                continue
            if os.path.basename(rel).lower() in MANIFEST_SKIP_NAMES:
                docs_skipped += 1
                continue
            lines.append("%s: %s" % (classify(rel, g_dirs), rel))
        zf.close()

        if not lines:
            print("跳过(无文件): %s" % zip_name, file=sys.stderr)
            continue

        lines.sort()
        content = "\n".join(lines) + "\n"
        u_count = sum(1 for l in lines if l.startswith("U: "))

        out_path = os.path.join(root, "packages", pkg_name, "manifest.install")
        if read_if_exists(out_path) == content:
            continue  # 无变化, 不打印不重写
        print("manifest %s: %d 文件 (U:%d G:%d)" % (zip_name, len(lines), u_count, len(lines) - u_count))
        if docs_skipped:
            print("  跳过说明/元数据文件: %d" % docs_skipped)
        if skipped:
            print("  跳过不安全路径: %s" % ", ".join(skipped), file=sys.stderr)
        if dry_run:
            print("  [dry-run] -> %s" % out_path)
        else:
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            tmp = out_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            os.replace(tmp, out_path)


def load_repo_json(path: str):
    """读取 repo.json; 缺失或损坏时重建空结构."""
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("packages"), list):
                return data
            print("警告: %s 结构异常, 重建" % path, file=sys.stderr)
        except json.JSONDecodeError:
            print("警告: %s 无法解析, 重建" % path, file=sys.stderr)
    return {"packages": []}


def process_upload(root: str, dry_run: bool):
    """处理 upload/ 原始输入: zip -> zips/, 图片 -> avif 图标, json -> info.json + repo.json."""
    upload_dir = os.path.join(root, "upload")
    if not os.path.isdir(upload_dir):
        return None

    repo_json_path = os.path.join(root, "repo.json")
    repo = load_repo_json(repo_json_path)
    entries = repo["packages"]
    repo_changed = False
    github_asset_cache = load_github_asset_cache(root)
    cache_changed = migrate_info_asset_ids(root, github_asset_cache, dry_run)
    app_etags = load_app_etag_cache(root)
    app_etags_changed = False

    # 清理历史遗留的空值可选字段 (写入侧已跳过, 此处迁移旧数据)
    for e in entries:
        for k in OPTIONAL_FIELDS:
            if k in e and is_empty(e[k]):
                del e[k]
                repo_changed = True

    zips_dir = os.path.join(root, "zips")

    # ── 第零遍: github_url/github 托管包自动拉取 (true 按 author/name 推导仓库;
    #    已有产物且内容未变则跳过; 版本号以 release tag 为准, 不回写 upload json;
    #    changelog: true 时把 release 更新内容写入 packages/{name}/changelog.md) ──
    github_failed = set()
    github_versions = {}
    github_asset_ids = {}
    for fname in sorted(f for f in os.listdir(upload_dir) if f):
        if not fname.lower().endswith(".json"):
            continue
        name, _ = os.path.splitext(fname)
        try:
            with open(os.path.join(upload_dir, fname), encoding="utf-8") as f:
                gdata = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(gdata, dict):
            continue
        if is_empty(gdata.get("github_url")) and gdata.get("github") is not True:
            continue
        if any(os.path.isfile(os.path.join(upload_dir, name + e))
               for e in (".zip",) + tuple(RAW_ENTRY_MAP)):
            print("github %s: 已存在本地 upload 安装包, 以本地为准" % name)
            continue
        status, version, asset_id, notes = fetch_github_package(
            root,
            name,
            gdata,
            dry_run,
            github_asset_cache["packages"].get(name),
        )
        if status == "failed":
            github_failed.add(name)
        else:
            # 归一化 github_url (true -> 仓库 URL; 钉定 tag 的 URL 原样保留)
            # 版本号不写回 upload json: github 包版本以 release tag 为准,
            # 由第二遍直接写入 packages/{name}/info.json, repo.json 不记录
            res = github_repo_of(gdata)
            norm = None
            if res and res[0] == "repo":
                if res[2] and isinstance(gdata.get("github_url"), str):
                    norm = str(gdata["github_url"]).split("?", 1)[0].rstrip("/")
                else:
                    norm = res[3].rstrip("/") + "/" + res[1]
            elif res and res[0] == "direct":
                norm = res[1]
            changes = []
            if norm and gdata.get("github_url") != norm:
                gdata["github_url"] = norm
                changes.append("github_url -> %s" % norm)
            if version:
                github_versions[name] = version
                cur = str(gdata.get("version", "")).strip()
                if cur and compare_versions(version, cur) < 0:
                    print("github %s: release 版本 %s 低于 json 记录 %s, info.json 以 release 为准"
                          % (name, version, cur), file=sys.stderr)
            else:
                print("github %s: 未能从 release tag 推导版本号, packages 的 info.json "
                      "将无版本记录" % name, file=sys.stderr)
            if asset_id is not None:
                identity = {"version": version or "", "asset_id": asset_id}
                if identity["version"] and github_asset_cache["packages"].get(name) != identity:
                    github_asset_cache["packages"][name] = identity
                    cache_changed = True
            if gdata.get("changelog") is True:
                update_release_changelog(root, name, notes, dry_run)
            if changes:
                if dry_run:
                    print("github %s: [dry-run] %s" % (name, "; ".join(changes)))
                else:
                    with open(os.path.join(upload_dir, fname), "w",
                              encoding="utf-8", newline="\n") as f:
                        json.dump(gdata, f, ensure_ascii=False, indent=4)
                    print("github %s: %s" % (name, "; ".join(changes)))

    # ── 第零点三遍: direct_url 直链自动拉取 (单文件 nro/ovl/bin 或 zip;
    #    版本可取 version_url + version_key, 不回写 upload json) ──
    direct_failed = set()
    direct_versions = {}
    for fname in sorted(f for f in os.listdir(upload_dir) if f):
        if not fname.lower().endswith(".json"):
            continue
        name, _ = os.path.splitext(fname)
        try:
            with open(os.path.join(upload_dir, fname), encoding="utf-8") as f:
                ddata = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(ddata, dict) or is_empty(ddata.get("direct_url")):
            continue
        if any(os.path.isfile(os.path.join(upload_dir, name + e))
               for e in (".zip",) + tuple(RAW_ENTRY_MAP)):
            print("direct %s: 已存在本地 upload 安装包, 以本地为准" % name)
            continue
        status, version = fetch_direct_package(root, name, ddata, dry_run)
        if status == "failed":
            direct_failed.add(name)
        elif version:
            direct_versions[name] = version

    # ── 第零点五遍: app_url 托管包自动拉取 (zip 内含 info.json/manifest.install,
    #    版本号从 zip 内 info.json 提取，不回写 upload json) ──
    app_versions = {}
    for fname in sorted(f for f in os.listdir(upload_dir) if f):
        if not fname.lower().endswith(".json"):
            continue
        name, _ = os.path.splitext(fname)
        try:
            with open(os.path.join(upload_dir, fname), encoding="utf-8") as f:
                adata = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(adata, dict):
            continue
        app_url = adata.get("app_url")
        if is_empty(app_url):
            continue

        if urllib.parse.urlsplit(app_url).hostname in APP_URL_SKIP_HOSTS:
            if name in app_etags:
                del app_etags[name]
                app_etags_changed = True
            preserved = read_info_json_version(
                os.path.join(root, "packages", name, "info.json"))
            print("app %s: 跳过拉取 (%s 已停用), 保留现有归档, version=%s"
                  % (name, urllib.parse.urlsplit(app_url).hostname,
                     preserved or "(未知)"), file=sys.stderr)
            continue

        if dry_run:
            version = ""
            dst_path = os.path.join(zips_dir, name + ".zip")
            if os.path.isfile(dst_path):
                try:
                    with zipfile.ZipFile(dst_path) as zf:
                        if "info.json" in zf.namelist():
                            info_data = json.loads(zf.read("info.json"))
                            if isinstance(info_data, dict):
                                v = info_data.get("version")
                                if isinstance(v, str) and v.strip():
                                    version = v.strip()
                except (zipfile.BadZipFile, json.JSONDecodeError, KeyError):
                    pass
            if version:
                app_versions[name] = version
                print("app %s: [dry-run] 将下载 %s -> zips/%s.zip (当前版本 %s)" %
                      (name, app_url, name, version))
            else:
                print("app %s: [dry-run] 将下载 %s -> zips/%s.zip (无本地缓存)" %
                      (name, app_url, name))
            continue

        tmp = os.path.join(upload_dir, ".app-%s.download" % name)
        dst_path = os.path.join(zips_dir, name + ".zip")
        headers = {"User-Agent": HTTP_UA}
        # app_url 站点 (nginx) 的 If-Modified-Since 是 exact 匹配, 本地 mtime
        # 对不上; 用上次响应的 ETag 做 If-None-Match, 未变化时直接 304。
        cached = app_etags.get(name)
        if cached and cached.get("url") == app_url and os.path.isfile(dst_path):
            headers["If-None-Match"] = cached["etag"]
        new_etag = None
        try:
            req = urllib.request.Request(app_url, headers=headers)
            with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
                new_etag = r.headers.get("ETag")
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError) and e.code == 304:
                # 版本取已发布的 info.json; 本地 zip 已剔除 info.json
                version = read_info_json_version(
                    os.path.join(root, "packages", name, "info.json"))
                if version:
                    app_versions[name] = version
                print("app %s: up-to-date (304), version=%s"
                      % (name, version or "(未知)"))
                continue
            print("app %s: 下载失败 (%s)" % (name, e), file=sys.stderr)
            try:
                os.remove(tmp)
            except OSError:
                pass
            continue

        version = ""
        try:
            with zipfile.ZipFile(tmp) as zf:
                if "info.json" in zf.namelist():
                    info_data = json.loads(zf.read("info.json"))
                    if isinstance(info_data, dict):
                        v = info_data.get("version")
                        if isinstance(v, str) and v.strip():
                            version = v.strip()
        except zipfile.BadZipFile as e:
            print("app %s: 下载内容不是有效 zip (%s), 保留现有归档" % (name, e),
                  file=sys.stderr)
            try:
                os.remove(tmp)
            except OSError:
                pass
            continue
        except (json.JSONDecodeError, KeyError) as e:
            print("app %s: 无法解析 zip 内 info.json (%s)" % (name, e), file=sys.stderr)

        if new_etag and (not cached or cached.get("url") != app_url
                         or cached.get("etag") != new_etag):
            app_etags[name] = {"url": app_url, "etag": new_etag}
            app_etags_changed = True
        elif not new_etag and name in app_etags:
            del app_etags[name]
            app_etags_changed = True

        if version:
            app_versions[name] = version

        # 重打包: 剔除第三方 zip 自带的元数据文件 (info.json / manifest.install / license…)
        dst = os.path.join(zips_dir, name + ".zip")
        repacked = dst + ".repack"
        _repack_zip_skip_meta(tmp, repacked)
        os.remove(tmp)

        if os.path.isfile(dst) and _files_equal(repacked, dst):
            os.remove(repacked)
            print("app %s: up-to-date, version=%s" % (name, version or "(未知)"))
            continue

        os.makedirs(zips_dir, exist_ok=True)
        os.replace(repacked, dst)
        print("app %s: %s -> zips/%s.zip, version=%s" % (name, app_url, name, version or "(未知)"))

    # 拉取可能新放入 upload/{name}.bin 等文件, 重新扫描, 让后续各遍可见
    files = sorted(f for f in os.listdir(upload_dir) if f)
    active_names = {
        os.path.splitext(fname)[0]
        for fname in files
        if fname.lower().endswith(".json")
        and os.path.isfile(os.path.join(upload_dir, fname))
    }

    # ── 第一遍: 移动原始 zip / 打包原始 nro、ovl / 安装清单 / 图标 (先于 json, 使对应检查准确) ──
    for fname in files:
        name, ext = os.path.splitext(fname)
        src = os.path.join(upload_dir, fname)

        if ext.lower() == ".zip":
            # app_url 包由 app_url 遍已下载到 zips/, 本地 upload zip 仅清理
            if name in app_versions and app_versions[name]:
                print("zip %s: 已由 app_url 下载, 清理 upload 副本" % fname)
                if not dry_run:
                    try:
                        os.remove(src)
                    except OSError:
                        pass
                continue
            dst = os.path.join(zips_dir, name + ".zip")
            print("zip %s -> %s" % (fname, os.path.relpath(dst, root)))
            if dry_run:
                print("  [dry-run] 移动")
            else:
                os.makedirs(zips_dir, exist_ok=True)
                os.replace(src, dst)
            continue

        if ext.lower() == ".install":
            # 外部托管包 (quark_url/github_url) 可选的手写安装清单,
            # 供其他客户端 (如 sphaira) 使用; 发布门槛见下方 json 检查
            dst = os.path.join(root, "packages", name, "manifest.install")
            print("install %s -> %s" % (fname, os.path.relpath(dst, root)))
            if dry_run:
                print("  [dry-run] 移动")
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.replace(src, dst)
            continue

        raw_entry = RAW_ENTRY_MAP.get(ext.lower())
        if raw_entry is not None:
            entry_rel = safe_rel(raw_entry.format(name=name))
            if entry_rel is None:
                print("跳过(非法安装路径): %s" % fname, file=sys.stderr)
                continue
            dst = os.path.join(zips_dir, name + ".zip")
            if os.path.isfile(dst) or os.path.isfile(os.path.join(upload_dir, name + ".zip")):
                print("跳过(已有 %s.zip, 以 zip 为准): %s" % (name, fname), file=sys.stderr)
                continue
            print("raw %s -> %s  (%s)" % (fname, os.path.relpath(dst, root), entry_rel))
            if dry_run:
                print("  [dry-run] 打包为 zip 并移除原文件")
            else:
                os.makedirs(zips_dir, exist_ok=True)
                tmp = dst + ".tmp"
                build_single_file_zip(tmp, entry_rel, src)
                os.replace(tmp, dst)
                os.remove(src)
            continue

        if ext.lower() in ICON_SOURCE_EXTS:
            icon_path = os.path.join(root, "packages", name, "icon" + ICON_EXT)
            print("icon %s -> %s" % (fname, os.path.relpath(icon_path, root)))

            if Image is None:
                print("  警告: 未安装 Pillow, 跳过图标转换", file=sys.stderr)
                continue

            if dry_run:
                print("  [dry-run] 转换为 AVIF")
                continue

            os.makedirs(os.path.dirname(icon_path), exist_ok=True)
            try:
                resized = convert_icon(src, icon_path)
            except OSError:
                print("  警告: 图片解析失败, 跳过: %s" % fname, file=sys.stderr)
                continue
            if resized:
                print("  缩放至最长边 %dpx" % ICON_MAX_SIDE)
            os.remove(src)
            continue

        if ext.lower() == ".json":
            continue  # 第二遍统一处理元数据

        print("忽略(不支持的类型): %s" % fname, file=sys.stderr)
    if reconcile_removed_packages(root, entries, active_names, dry_run):
        repo_changed = True

    # ── 第一遍半: zip 条目名归一化 (必须在第二遍算 CRC32 之前, 否则 repo.json
    #    记录的 CRC32 与最终归档不一致) ──
    normalize_zip_entries(root, dry_run)

    # ── 第二遍: 元数据 json -> info.json + repo.json (同时统一缩进) ──
    for fname in files:
        name, ext = os.path.splitext(fname)
        if ext.lower() != ".json":
            continue
        src = os.path.join(upload_dir, fname)

        with open(src, encoding="utf-8") as f:
            raw = f.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            # 坏 JSON(如多余逗号): 只跳过该条目, 绝不拖垮整批发布
            print("跳过(JSON 无法解析, 未写入 repo.json/packages): %s (%s)" % (fname, e),
                  file=sys.stderr)
            continue
        if not isinstance(data, dict):
            print("跳过(非对象 JSON): %s" % fname, file=sys.stderr)
            continue

        # GitHub 拉取失败但已有发布 ZIP 时继续刷新本地元数据/CRC32;
        # 只有从未取得归档的条目才跳过,避免用失败响应覆盖记录。
        if name in github_failed and not os.path.isfile(os.path.join(zips_dir, name + ".zip")):
            print("跳过(github 拉取失败且无本地归档, 未写入 repo.json/packages): %s" % fname,
                  file=sys.stderr)
            continue
        # direct_url 同理: 拉取失败但已有归档时继续刷新元数据, 否则跳过
        if name in direct_failed and not os.path.isfile(os.path.join(zips_dir, name + ".zip")):
            print("跳过(direct 拉取失败且无本地归档, 未写入 repo.json/packages): %s" % fname,
                  file=sys.stderr)
            continue

        # ── 安装包检查: 本地 zip/nro/ovl/bin 直接发布; quark 托管须填写
        #    custom_dir 和 uninstall_dir (整包解压目标/卸载目录) ──
        if not has_install_payload(root, name):
            if externally_hosted(data):
                if not is_empty(data.get("quark_url")):
                    if is_empty(data.get("custom_dir")) or is_empty(data.get("uninstall_dir")):
                        print("跳过(quark 外部托管须填写 custom_dir 和 uninstall_dir): %s" % fname,
                              file=sys.stderr)
                        continue
            else:
                print("跳过(无安装包, 未写入 repo.json/packages): %s" % fname,
                      file=sys.stderr)
                continue

        # ── 归一化: 剔除空值 (只留非空), name 与文件名核对 ──
        # github 托管包: version 以 release tag 为准, 从 upload json 移除 (不记录)
        gh_version = github_versions.get(name)
        direct_version = direct_versions.get(name)
        is_gh = (gh_version is not None or not is_empty(data.get("github_url"))
                 or data.get("github") is True)
        changed = False
        for k in list(data.keys()):
            if is_empty(data[k]):
                del data[k]
                changed = True
        # 只有真正从 release 取到版本时才丢弃 upload json 的 version; 本地安装包
        # 优先或 release 查询失败时, 保留声明的版本, 否则条目会丢失版本号.
        if is_gh and "version" in data and gh_version is not None:
            print("github %s: 移除 upload json 中的 version (版本以 release 为准)" % name)
            del data["version"]
            changed = True
        if "name" not in data or is_empty(data["name"]):
            data["name"] = name  # 空/缺失时按文件名补全
            changed = True
        elif data["name"].lower() != name.lower():
            print("  警告: %s 的 name \"%s\" 与文件名 \"%s\" 不一致, 以文件名为准"
                  % (fname, data["name"], name), file=sys.stderr)

        # 统一格式: 4 空格缩进, 顺带去掉 tab/行尾空白 (数据未变也重写)
        canonical = json.dumps(data, ensure_ascii=False, indent=4)
        if changed or raw != canonical:
            reasons = []
            if changed:
                reasons.append("剔除空值/补全 name")
            if raw != canonical:
                reasons.append("统一缩进")
            if dry_run:
                print("  [dry-run] 重写 %s (%s)" % (fname, "/".join(reasons)))
            else:
                tmp = src + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(canonical)
                os.replace(tmp, src)

        # info.json 是客户端协议，只保存客户端需要的版本号。
        # GitHub 抓取失败时 gh_version 为 None, version 会退化成空串; 此时绝不能把
        # 已有 info.json 的版本清空 —— 客户端读到空版本会直接判为「无更新」, 更新
        # 提示永久失效 (2026-09-23 WIZBOX/nextendo 即被清空)。与 repo.json 侧
        # 「不用失败响应覆盖记录」的保护保持一致。
        # app_url 包的版本号从 zip 内 info.json 提取，优先于 upload json 的 version。
        if gh_version is not None:
            version = str(gh_version)
        elif direct_version:
            version = str(direct_version)
        elif name in app_versions and app_versions[name]:
            version = str(app_versions[name])
        else:
            version = str(data.get("version", ""))
        info_path = os.path.join(root, "packages", name, "info.json")
        if not version:
            preserved = read_info_json_version(info_path)
            if preserved:
                print("info %s: 版本未知, 保留既有 version=%s" % (fname, preserved),
                      file=sys.stderr)
                version = preserved
        zip_crc32 = file_crc32(os.path.join(root, "zips", name + ".zip"))
        # crc32 与 repo.json 同源 (同一个 zip_crc32): 客户端自更新据此把归档 URL
        # 拼成 ?v=<crc32> 并校验字节, 边缘缓存发旧归档时能直接判死。
        # 没有归档 (quark 托管) 时不写该字段, 客户端退回裸 URL。
        info_payload = {"version": version}
        if zip_crc32:
            info_payload["crc32"] = zip_crc32
        info_content = json.dumps(info_payload, ensure_ascii=False)
        if read_if_exists(info_path) != info_content:
            print("info %s: version=%s crc32=%s"
                  % (fname, version or "(空)", zip_crc32 or "(无归档)"))
            if dry_run:
                print("  [dry-run] -> %s" % os.path.relpath(info_path, root))
            else:
                os.makedirs(os.path.dirname(info_path), exist_ok=True)
                tmp = info_path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(info_content)
                os.replace(tmp, info_path)

        # ── repo.json: 全新追加 / 已存在只更新实际变化的字段 ──
        # github 包的 version 取 release tag (gh_version), 不回写 upload json
        def entry_value(k):
            if k == "version":
                if gh_version is not None:
                    v = gh_version
                elif direct_version:
                    v = direct_version
                elif name in app_versions and app_versions[name]:
                    v = app_versions[name]
                else:
                    v = data.get("version")
                return None if isinstance(v, bool) or v is None else str(v)
            if k == "crc32":
                return zip_crc32
            if k == "hasIcon":
                return package_has_icon(root, name)
            return data.get(k)

        existing = next((e for e in entries if e.get("name") == name), None)
        if existing is None:
            entry = {"name": name}
            for k in ENTRY_FIELDS:
                v = entry_value(k)
                if v is None:
                    continue
                if k not in OPTIONAL_FIELDS or not is_empty(v):
                    entry[k] = v
            entries.append(entry)
            repo_changed = True
            print("repo.json: 追加新条目 %s" % name)
        else:
            changed_keys = []
            # 旧版生成器把 direct_url 写进了目录, 重新发布时清掉 (见 check_repo_payloads)。
            if "direct_url" in existing:
                del existing["direct_url"]
                changed_keys.append("direct_url")
            for k in ENTRY_FIELDS:
                v = entry_value(k)
                if k == "crc32" and v is None:
                    if k in existing:
                        del existing[k]
                        changed_keys.append(k)
                    continue
                if v is None:
                    continue
                if (k not in OPTIONAL_FIELDS or not is_empty(v)) and existing.get(k) != v:
                    existing[k] = v
                    changed_keys.append(k)
            if changed_keys:
                repo_changed = True
                print("repo.json: 更新条目 %s (%s)" % (name, ", ".join(changed_keys)))

    if reconcile_has_icon(root, entries):
        repo_changed = True

    if repo_changed and not dry_run:
        tmp = repo_json_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(repo, f, ensure_ascii=False, indent=4)
        os.replace(tmp, repo_json_path)
        print("repo.json 已更新")
    if cache_changed and not dry_run:
        write_github_asset_cache(root, github_asset_cache)
        print("github asset cache 已更新")
    if app_etags_changed and not dry_run:
        write_app_etag_cache(root, app_etags)
        print("app etag cache 已更新")
    return active_names


def main() -> int:
    parser = argparse.ArgumentParser(description="repo 源批量发布: manifest + upload 同步")
    parser.add_argument("--dir", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        help="repo 根目录 (含 zips/ packages/ upload/ repo.json), 默认脚本所在仓库根目录")
    parser.add_argument("--config-dirs", default="config",
                        help="映射为 G 命令的顶层目录, 逗号分隔; 默认 config")
    parser.add_argument("--dry-run", action="store_true", help="只打印, 不写文件/不移动")
    args = parser.parse_args()

    root = os.path.abspath(args.dir)
    g_dirs = set(d.strip() for d in args.config_dirs.split(",") if d.strip())

    active_names = process_upload(root, args.dry_run)
    process_manifest(root, g_dirs, args.dry_run, active_names)
    if not check_repo_payloads(root, load_repo_json(os.path.join(root, "repo.json"))):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())