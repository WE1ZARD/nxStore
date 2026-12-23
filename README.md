# 参与建设

## 参与方式

- 建议使用 PR
- 不会 PR 的朋友：直接在 issue 里传文件，审核后自动入库。

### 提交流程

1. 点击 **New issue** 提交以下内容到附件
   - `{name}.zip` 非加密压缩包, zip格式
   - `{name}.json` [基本信息](#基本信息)
   - `{name}.jpg` 封面[图标](#图标要求) (可选)
2. 等待维护者审核；通过后维护者回复 `/publish` → 系统自动抓取附件 → 自动开 PR
3. PR 复核合并 → 自动跑 `gen_manifest` 入库 (内层 zip → `zips/`，json → `repo.json`)→ 自动更新网站商店

> **附件上限约 25MB**；超出请用夸克网盘, "quark_url": "分享id",
> `/publish` 只有维护者可触发；校验不通过时**不会产生 PR**，issue 会收到带错误位置 (行:列)的回复。


### 入库规则

提交会经过 `tools/validate_package.py` 两道校验 (**开 PR 前** + **入库前**)：

**🚫 硬错误 — 会被拦截，必须修正**
- JSON 无法解析 (含**多余逗号**如 `{"a":1,}` 等，报错会带 行:列 定位)
- `name` 缺失 / 非法 (**只能使用英文/数字/`._-`**，且与文件名一致；不能中文或其他语言)
- `title` 缺失 (显示名可用中文; 安装路径只由 `name` 决定)
- `author`缺失, 来源作者必填, 尤其是闭源应用
- `description` 中文描述
- `category` 缺失 / 不在分类表 (**分类只能使用英文**，见上文分类表；不能中文)
- `subcategory` (**子分类只能使用英文** 不能中文)
- `subcategory_cn` 写非中文的标题
- `quark_url` 托管但缺 `custom_dir` / `uninstall_dir`
- `github_url` 不是 `http(s)://` 链接或 `true`
- `direct_url` 不是完整链接

**😐 仅警告 — 不拦截，但建议补齐**
- `subcategory` 与 `subcategory_cn` 不成对


## 图标要求

- 命名: {name}.jpg
- 尺寸: 128px 或 256px
- 非必需项


## 基本信息

```json
{
	"category": "分类",
	"subcategory": "子分类", 
	"subcategory_cn": "子分类名",
	"name": "文件名",
	"title": "显示标题(可中文)",
	"description": "中文简单描述",
	"author": "作者",
	"version": "版本号",
	"quark_url": "夸克分享链接id",
	"github_url": "开源下载页",
	"direct_url": "完整直链下载链接",
	"version_url": "版本接口地址 (direct_url 托管时自动取版本)",
	"version_key": "版本接口 JSON 字段路径 (如 data.versionText)",
	"custom_dir": "自定义安装路径",
	"uninstall_dir": "自定义卸载路径"
}
```

- 命名: 
	- {name}.json.template -> {name}.json
	- 比如 `wiz.json, wiz.zip, wiz.jpg`
- `quark_url`:
	- 夸克分享 id。仓库内同时有 `zips/{name}.zip` 时视为**镜像**: 网站与
	  WIZBOX 优先从夸克下载, 本地归档继续用于 CRC32/manifest 校验和兜底,
	  不要求 `custom_dir` / `uninstall_dir`
	- 仓库内没有本地归档时才是纯夸克托管, 此时必须填写 `custom_dir` /
	  `uninstall_dir`, 否则跳过不发布
- `custom_dir`, `uninstall_dir`: 
	- 仅纯 quark 托管 (无本地 ZIP) 时必填
- `github_url`: 
	- 填写 release 地址 (`https://github.com/{owner}/{repo}/releases`, 比如: `https://github.com/WE1ZARD/Magic-Suite/releases`) 
	- 也支持 Gitea/Forgejo 实例的仓库页或 release 地址 (如 `https://git.nextendo.network/NextendoNetwork/Prelude-Nextendo/releases`)
	- 也支持 GitLab 仓库页或 release 地址 (如 `https://gitlab.com/komanx-dev/KomaNX` 或 `https://gitlab.com/komanx-dev/KomaNX/-/releases/v2.2.0`)
	- 填 `true` 仅当包名与仓库名相同时自动获取
- `direct_url`:
	- 填完整直链时自动下载入库: 单文件 `.nro/.ovl/.bin` 直接打包, `.zip` 剔除第三方元数据后入库
	- 每次发布流程重新拉取, 内容未变则跳过; `upload/` 有同名包时以本地为准
	- tomod.cn 的 `downloadId` 参数可省略 (省略时服务端不计下载量)
	- 该字段只是入库拉取来源, **不会写入 repo.json**: 客户端始终下载 `zips/{name}.zip`, `crc32` 也只对该归档计算。把直链写进目录会让客户端绕过归档, 直链内容一变就必然 CRC32 校验失败
- `version_url` / `version_key`:
	- direct_url 托管包的版本来源 (JSON 接口 + `.` 分隔的字段路径), 不填则用 `version`
	- 例: `"version_url": "https://tomod.cn/api/v1/clientReleases/current"`, `"version_key": "data.versionText"`
- `changelog`: 
	- 填 `true` 时把 release 的更新内容写入 `packages/{name}/changelog.md`(仅 github_url 托管包)
- `version`: 
	- github_url 托管包**不需要填写**
	- github_url 托管包取 release tag 并归一化: 去掉 `v` / `release-` 前缀及 `{name}-v` / `{name}-` 项目名前缀 (如 `SwitchTVBox-v0.4.45` -> `0.4.45`)
	- quark 分享id, 必须填写
- `crc32`:
	- 由 `gen_manifest.py` 对 nxStore 最终托管 ZIP 自动生成,无需提交者填写
	- 上传 ZIP、单文件自动打包和 release 拉取条目都必须生成 CRC32
	- 托管包以 release tag + 资产 id 判断缓存 (GitHub / Gitea / Forgejo / GitLab 均适用)；生成器私有状态保存在 `.github/github-asset-cache.json`，不进入客户端 `repo.json` / `packages/*/info.json`
	- 已发布版本仍应避免覆盖同 tag 资产；需要重发时优先提升版本号
	- 只有纯 `quark_url` 托管 (仓库无本地归档) 不生成 CRC32; 夸克镜像仍按本地 ZIP 生成
- zip 条目名:
	- 入库时自动归一化为相对路径 (去前导 `/`, 反斜杠转正斜杠), 与 `packages/{name}/manifest.install` 同一坐标系
	- 客户端按 manifest 路径逐字匹配 zip 条目名; 第三方归档的 `/switch/...` 绝对路径写法不归一化会整包安装失败
	- `switch/` 之外的 `.nro` 入库时统一重定位为 `switch/{name}/{name}.nro` (剥离版本后缀, 如 `SwitchTVBox-0.4.45.nro` -> `switch/SwitchTVBox/SwitchTVBox.nro`); 根目录 `hbmenu.nro` 保持原位
```
| 分类 | 英文名 | 中文名 |
|------|--------|--------|
| emu | Emulators | 模拟器 |
| game | Games | 游戏 |
| nro | Homebrew | 相册工具 |
| ovl | Overlays | 特斯拉插件 |
| patches | Patches | 增强补丁 |
| pkgs | Packages | 特斯拉插件包 |
| sys | System | 系统相关 |
| sysmod | SysMod | 系统模块 |
```
