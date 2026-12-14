# YYX书库（YYX Library）

> 跨平台个人书库管理与阅读器（Flutter）：macOS / Windows / Linux 桌面端 + **Web 端（NAS 网页版）**。
> Web 端推荐**服务端查询**形态：书库留在 NAS 上（只读），查询与章节标题索引在服务端完成，
> 客户端只渲染——大库（数 GB / 数万本）下依然秒开、秒搜；也保留浏览器内
> SQLite(WASM) 经 HTTP Range 直读的零服务端形态（适合中小库或纯静态托管）。

书架管理、阅读器、导入导出、统计、标签。

支持平台：**macOS / Windows / Linux 桌面端**（主力）+ **Web**（浏览器预览/轻量使用）。

## 运行

```bash
flutter pub get

# 桌面端（Windows 示例）
flutter run -d windows

# Web 端
flutter run -d chrome
flutter build web          # 产物在 build/web/，可直接静态部署
```

Web 本地预览需正确服务 wasm MIME（不要用 file:// 打开）：

```bash
python -m http.server -d build/web 8080
```

## 特色功能

- **多编码导入**：TXT 自动探测 UTF-8 → GBK/GB18030 → Big5（纯 Dart 解码，桌面/Web 行为一致）；乱码时可在「设置-导入设置」手动指定编码
- **智能章节切分**：识别「第X章/节/回/卷、Chapter N、N.」等模式；同名标题去重保留内容最长者（兼容网页抓取文本的「目录区+正文区」双标题格式）
- **搜索按字段与相关性**：搜索框可选 书名（默认）/ 作者 / 全部字段；结果按相关性排序（书名精确 > 前缀 > 包含 > 作者 > 简介 > 章节标题）；简繁变体同搜（查「小说」可命中「小說」）
- **阅读器键盘导航**：↑/↓ 滚动正文、PgUp/PgDn 按视口翻页、←/→ 上一章/下一章；Ctrl+加/减 调字号
- **繁简切换**：阅读器顶栏一键切换 原文/简体/繁体（内置 OpenCC 词典，词组级转换）
- **章节标题索引**：服务端为全库章节标题建索引（千万行级毫秒检索），支撑大库章节名搜索与相关性分级
- **大库性能优化**：书架/搜索/统计接口针对数万本规模做了批量聚合、计数缓存与索引化（书库 184GB / 6.7 万本 / 2167 万章实测：书架翻页 0.7s、书名搜索 0.3s、统计页 0.01s）
- **SQL 备份**：全平台通用的 .sql 备份/恢复，Web 端数据可迁移到桌面端（反之亦然）
- **跨系统共享书库**：三层相对路径设计——① 书库扫描文件夹可填相对路径（如 `novels`、`H`，以程序所在目录为基准）② 书籍路径默认存为相对程序目录的形式 ③ 存量数据迁移时自动识别旧系统的绝对路径前缀（如 macOS 挂载路径）一并转换。把程序、`novels/`、`H/` 放同一目录，配合「自定义数据库路径」指向同步盘，macOS/Windows/Linux 可共用同一份库

## 打包

桌面端不支持交叉编译，各平台包需在对应系统构建，见 `tool/PACKAGING.md`。Windows：`flutter build windows --release` 后压缩 `build\windows\x64\runner\Release\`；macOS/Linux 分别运行 `tool/package_macos.sh` / `tool/package_linux.sh`。

## Web 端说明

- 数据保存在浏览器 **IndexedDB**（SQLite WASM），与桌面端数据库互不相通
- 导入：支持选择 TXT/EPUB/PDF/MOBI/AZW3 文件（浏览器读取字节导入）；TXT 支持 UTF-8/GBK/GB18030/Big5 自动探测与手动指定
- 导出：TXT/EPUB/PDF/Kindle 逐本触发浏览器下载
- 桌面专属功能（书库文件夹扫描、批量文件夹导入、缓存清理、自定义数据库路径）在 Web 端隐藏；备份/恢复以 SQL 下载/上传实现

详细架构与功能矩阵见 `docs/REQUIREMENTS.md` 附录 C。

## 文档

- `docs/PRD_FLUTTER.md` 产品需求
- `docs/DESIGN_FLUTTER.md` 技术设计
- `docs/REQUIREMENTS.md` 需求实现对照与缺陷清单
- `docs/USER_GUIDE.md` 用户指南
- `docs/GUI_TEST_PLAN.md` GUI 测试用例矩阵

## 部署形态（新增：服务端 API 模式）

Web 端支持两种 NAS 部署形态：

| 形态 | 说明 |
|------|------|
| **NAS 直读**（浏览器 SQLite WASM + HTTP Range） | 零服务端计算，任意静态服务器即可；适合中小库 |
| **服务端 API 模式（推荐）** | 查询与章节标题索引都在服务端，客户端只渲染；**大库（数 GB / 数万本）唯一可用的形态** |

实测对比（4,529 本 / 69.8 万章 / 5.1GB 库）：

| 指标 | NAS 直读 | 服务端 API |
|------|---------|-----------|
| 书库加载 | ~60s | **~15s** |
| 章节标题搜索 | ❌ `disk I/O error`（全表扫描退化） | **0.5s**（服务端索引） |
| 内存 | 浏览器 WASM 堆承载大库 | 浏览器零负担 |

| 形态 | 目录 | 适用 |
|------|------|------|
| Web 静态（nginx/Docker） | `deploy/web/` | 任意静态托管，数据在浏览器本地 |
| 服务端 API（Docker） | `deploy/api/` | UGOS Pro 等支持 Docker 的 NAS（shelf + SQLite + 标题索引） |
| fnOS 原生应用（fpk） | `deploy/fnos/` | fnOS：Python 服务端 + Web UI 打包为应用，应用中心安装 |
| UGOS Pro 应用（upk） | `deploy/ugos/` | 绿联云应用中心上架（Docker 应用，内置示例书库） |

客户端会自动探测同源 `GET /api/health`：存在则进入服务端 API 模式
（书库/搜索/进度书签笔记全部由服务器共享），不存在则回退原有行为。

### 首次安装的初版书库（示例书库）

UGOS / fnOS 形态内置一部**公版示例书库**（四大名著，古籍原文取自维基文库，
见 `deploy/ugos/fetch_demo_texts.py`）。用户尚未放置自己的 `novelmgt.db` 时，
服务端以 `--demo-db` 退回示例库，界面直接可浏览、阅读与检索；
放入自有书库后重启即切换（`/api/health` 的 `demo` 字段标明当前是否示例库）。

### fnOS 应用构建

```bash
flutter build web --release          # 生成 build/web
deploy/fnos/build_fpk.sh             # 输出 deploy/fnos/dist/novelmgt-fnos-<version>.fpk
```

安装后向导里填写只读书库路径（如 `/vol1/mnt/<server>/.../novelmgt.db`，或本机 `/volume3/.../novelmgt.db`）
与可写状态库路径（进度/书签/笔记 + 标题索引，默认在应用数据目录）。

实测（4,529 本 / 69.8 万章 / 5.1GB 库）：书库加载约 15s，书名/章节标题搜索 0.5s 内返回；
章节标题索引首次启动后台构建约 1 分钟，落状态库、重启复用。

---

## English / 英文对照

### YYX Library — cross-platform personal library manager & reader (Flutter)

Desktop apps for macOS / Windows / Linux plus a **Web app for NAS**. Bookshelf management, reader, import/export, statistics, tags.

### Architecture

| Mode | Description | Best for |
|------|-------------|----------|
| **Server-query mode (recommended)** | Library stays on the NAS; queries and the chapter-title index run server-side, the client only renders | **Large libraries (multi-GB / tens of thousands of books)** — the only mode that scales there |
| Browser-local mode | In-browser SQLite (WASM) reading the DB over HTTP Range requests | Small/mid libraries, static hosting |

The client auto-probes `GET /api/health` on same origin: if present it switches to server mode (library, search, progress, bookmarks and notes all shared via the server); otherwise it falls back to the original local behavior.

Deployment packages in `deploy/`:

| Target | Directory | Notes |
|--------|-----------|-------|
| UGOS Pro app (upk) | `deploy/ugos/` | UGREEN App Center (Docker app, demo library bundled) |
| fnOS native app (fpk) | `deploy/fnos/` | fnOS App Center (Python server + Web UI) |
| Static web | `deploy/web/` | Any static hosting, data stays in the browser |
| Server API (Docker) | `deploy/api/` | NAS platforms with Docker (shelf + SQLite + title index) |

Benchmarks (4,529 books / 698k chapters / 5.1 GB): shelf load ~15s, title/chapter search < 0.5s in server mode vs ~60s shelf load and failing full-table scans in browser-local mode.

### Features

- **Multi-encoding import**: TXT auto-detects UTF-8 → GBK/GB18030 → Big5 (pure Dart decoder, identical behavior on desktop and Web); encoding can be pinned in Settings → Import
- **Smart chapter splitting**: recognizes 第X章/节/回/卷, `Chapter N`, `N.` patterns; same-title dedup keeps the longest content — tolerates web-scraped files that carry duplicated "table-of-contents + body" headings (a 120-chapter Hongloumeng used to collapse into 5 stub chapters before the fix)
- **Field & relevance search**: choose the search field — Title (default) / Author / All fields; results are relevance-ranked (exact title > prefix > contains > author > summary > chapter title); simplified/traditional variants are searched together (querying 「小说」 matches 「小說」)
- **Reader keyboard navigation**: ↑/↓ scroll, PgUp/PgDn page by viewport, ←/→ previous/next chapter; Ctrl+= / Ctrl+- adjust font size
- **Simplified/Traditional toggle**: one click in the reader toolbar (bundled OpenCC dictionary, phrase-level conversion, e.g. 头发→頭髮)
- **Chapter-title index**: the server indexes every chapter title of the whole library (tens of millions of rows, millisecond lookups), powering chapter-name search and relevance ranking on huge libraries
- **Large-library performance**: shelf/search/stats endpoints use batched aggregation, cached counters and index-backed lookups (measured on a 184 GB library with 67.9k books / 21.7M chapters: shelf paging 0.7s, title search 0.3s, stats 0.01s)
- **SQL backup**: portable .sql backup/restore across Web and desktop
- **Shared library across machines**: three-layer relative-path design — ① scan folders accept relative paths (e.g. `novels`, `H`, resolved against the app directory) ② book paths are stored relative to the app directory ③ legacy absolute paths are auto-migrated on data migration. Keep the app, `novels/` and `H/` in the same folder and point "database path" at a synced drive to share one library across macOS/Windows/Linux

### Run

```bash
flutter pub get

# Desktop (Windows example)
flutter run -d windows

# Web
flutter run -d chrome
flutter build web          # output in build/web/, deployable as static files
```

For local Web preview, serve proper wasm MIME (do not open via file://):

```bash
python -m http.server -d build/web 8080
```

### Web notes

- Server mode stores data on the NAS (`db/` library + `state/` progress/bookmarks/notes), shared across devices
- Browser-local mode stores data in **IndexedDB** (SQLite WASM), independent from desktop databases
- Import: TXT/EPUB/PDF/MOBI/AZW3 file picking (bytes read in-browser); TXT encodings auto-detected or pinned manually; on Web, imports are persisted through the server write API
- Export: TXT/EPUB/PDF/Kindle downloads per book
- Desktop-only features (library-folder scanning, folder batch import, cache cleanup, custom DB path) are hidden on Web; backup/restore use SQL download/upload

### Packaging

Cross-compiling desktop apps is unsupported — build per platform, see `tool/PACKAGING.md`. Windows: `flutter build windows --release` then zip `build\windows\x64\runner\Release\`; macOS/Linux: `tool/package_macos.sh` / `tool/package_linux.sh`.

NAS app packages (UGOS Pro UPK / fnOS fpk): see `deploy/ugos/build_upk.sh` (Linux build machine with docker + ugcli required).

Full architecture & feature matrix: `docs/REQUIREMENTS.md` appendix C; GUI test-case matrix: `docs/GUI_TEST_PLAN.md`; user guide (Chinese): `docs/USER_GUIDE.md`.

## License / 许可

MIT — see [LICENSE](LICENSE).
