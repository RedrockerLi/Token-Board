# 品牌标识

Token Board 的标识是一枚几何 **TB** 字母组合：左侧炭墨 T，右侧上下两个 B 字碗。两个 B 字碗同时是两根横向用量条，碗内的胶囊表示一段 Token 计量，对应产品「代理计量 + 用量看板」的两面。配色取自仪表盘本身的设计变量，标识与界面使用同一套暖纸、陶土、炭墨与赭石。

## 资产清单

全部资产为 SVG，位于 `static/brand/`，仪表盘通过 `/static/brand/<文件名>` 访问（该路径在访问口令保护下保持公开，登录页可直接引用）。

| 文件 | 用途 | 尺寸（viewBox） |
|------|------|------|
| `token-board-mark.svg` | 主标识，浅色底；侧边栏、apple-touch-icon | 128 × 128 |
| `token-board-mark-dark.svg` | 主标识，深色底 | 128 × 128 |
| `token-board-mark-mono.svg` | 单色无底框，填充为 `currentColor`，内联到 HTML 后随文字颜色变化；用于印章、水印、单色印刷 | 128 × 128 |
| `favicon.svg` | 浏览器标签页图标；笔画按 16–32px 显示加粗 | 64 × 64 |
| `token-board-wordmark.svg` | 横版组合（标识 + 字标 + 描述语），浅色底；登录页 | 388 × 96 |
| `token-board-wordmark-dark.svg` | 横版组合，深色底 | 388 × 96 |
| `token-board-banner.svg` | README / 文档头图，浅色主题 | 960 × 240 |
| `token-board-banner-dark.svg` | README / 文档头图，深色主题 | 960 × 240 |

## 使用位置

| 位置 | 资产 |
|------|------|
| `templates/index.html` 标签页图标 | `favicon.svg` |
| `templates/index.html` 侧边栏 | `token-board-mark.svg`（35px，`.sidebar__logo-mark`） |
| `app/dashboard_auth.py` 登录页 | `favicon.svg`、`token-board-wordmark.svg` |
| `README.md` 头图 | `token-board-banner.svg` / `token-board-banner-dark.svg`，按 GitHub 配色主题切换 |

## 配色

| 角色 | 色值 | 对应设计变量 |
|------|------|------|
| 暖纸底 | `#FFFDFA` → `#F3EEE7` | `--color-surface` / `--color-bg` |
| 炭墨（T、下碗） | `#231F1D` | `--color-text` |
| 陶土（上碗渐变） | `#CC694E` → `#A24D38` | `--color-primary` |
| 赭石（下碗胶囊） | `#E3A648`（深色底 `#D4963B`） | 图表色板 Burnished Ochre |
| 深色底 | `#342D29` → `#1E1A18` | — |
| 深色底字形 | `#F7F3ED` | — |

## 使用规则

- 浅色界面用 `token-board-mark.svg`，深色界面用 `token-board-mark-dark.svg`；不要给主标识另加底色或描边。
- 显示尺寸小于 32px 时用 `favicon.svg`，它的笔画和胶囊按小尺寸单独调整过。
- 标识四周至少留出标识边长 1/8 的空白。
- 不拉伸、不旋转、不改动 T 与 B 的相对位置，不替换单个部件的颜色。只需要单色时使用 `token-board-mark-mono.svg`。
- 字标字体使用系统无衬线（SF Pro Display / Segoe UI / Roboto），字重 700，字距 −0.02em，与侧边栏 `.sidebar__logo-text` 一致。
