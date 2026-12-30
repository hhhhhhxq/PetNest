# PetNest

PetNest 是一个基于 Python 3.12+ 与 PySide6 的跨平台轻量桌面宠物播放器。它支持由 `pet.json` 配置的透明 PNG 序列帧，也内置可换装、响应键鼠的实时绘制宠物。

目前以 Windows 10/11 为主要目标；macOS 已支持基础桌宠运行和自定义系统光标，并在 macOS 实机完成开发环境验证。Linux 会安全降级，便于后续扩展。

## 当前功能与边界

- 透明、无边框、置顶桌宠；支持缩放、悬停、点击、拖动、释放及位置保存。
- 可选的宠物旁轻量便签本；鼠标悬浮宠物后可从道具箱旁打开，支持普通便签、待办清单和提醒事项，内容仅保存在本机。
- 宠物旁可显示工作日上下班倒计时；可在设置中开关并调整上下班时间。
- 宠物包自动校验、扫描、切换与重新加载；随项目提供 Pillow 生成的 `sample_pet`。
- 系统托盘提供显示/隐藏、暂停、切换宠物、宠物与动作交换中心、逐动作时长编辑、重新加载、设置和退出；旧的精灵图/下班动画入口仍保留兼容。
- Codex 用量面板可读取当前 ChatGPT/Codex 账号的滚动周额度、账号 Token 汇总，并统计当前电脑在本额度周期内的 Token。
- 托盘「Tibo 动态…」可独立查看和搜索 @thsottiaux 的 X 公开帖子与回复。
- 附近设备可私聊、进入普通局域网群聊，或自行加入固定的“局域网预警组”；预警组支持聊天和带全屏红色闪烁的危险预警，会话记录不落盘。
- 鼠标样式可在 Windows 和 macOS 替换主题包含的普通箭头、文本、忙碌、移动及缩放光标；macOS 通过 WindowServer 光标注册表原生替换，并在关闭功能或退出时恢复此前的系统样式。
- macOS 原生光标实现参考 [Mousecape](https://github.com/alexzielenski/Mousecape) 的公开架构，依赖未公开的 WindowServer 接口；当前已在 macOS 15.7.7 验证，系统升级后仍需重新做替换与恢复测试。
- 本机 TCP 事件接口只监听 `127.0.0.1`，支持 `agent.working`、`agent.success` 等通用事件。
- 第一阶段不实现自动行走、重力、多宠物、在线商店或云同步；Codex 用量面板不接管登录、不保存认证凭据。
- 可从托盘或「设置 → 显示与窗口」开启「幽灵模式」。此模式以 50% 不透明度显示桌宠，桌宠窗口的整个区域均允许点击落到下方窗口。
- macOS 系统空闲、会话事件目前是安全 fallback。自动启动位于「设置 → 应用与更新 → 启动管理」：macOS 13+ 打包版使用系统登录项，源码版使用当前用户的 `~/Library/LaunchAgents/com.petnest.source.plist`，下次登录后启动。源码版请保留项目目录和 Python 虚拟环境；关闭开关不会退出正在运行的桌宠，主动退出后不会自动重启。正式发布前仍需完成签名产物的 macOS 回归测试。

## 键盘猫与我的宠物

打开「宠物与动作 → 我的宠物」，选择「键盘猫」，点击「让它陪我」。查看列表不会立即切换宠物；原有宠物继续使用动作管理，键盘猫提供独立的猫咪毛色、小键盘配色、看向鼠标和摸头设置。托盘「切换宠物」仍然可用。每只宠物分别记忆大小、跟随与键盘互动偏好。

Windows 和 macOS 键盘猫共用同一套 Qt 绘制与动作计算，沿用 KuroCat v1.2.1 的动画几何，并叠加 PetNest 自定义外观；不再按平台切换猫咪形象。支持呼吸、眨眼、睡觉、转头、摸头、短按字母气泡、多键敲爪与脚部反馈、移动鼠标时操纵小鼠标、快速移动时的追逐反应。预览也响应鼠标；未授权时可在本页试按键，授权后跟随全局键盘。两端使用相同花纹遮罩、固定 sRGB 配色与内置 Noto Sans 字形轮廓，字母气泡不依赖系统字体；输入监听分别使用 macOS 事件监听和 Windows 原生钩子。启用「跟我敲键盘」与设置中的键盘活动开关共用一个状态。

「我的宠物 → 自定义配色与白斑」提供纯色、重点色、渐层、虎斑、玳瑁、三花六种花纹。虎斑不按颜色拆分类别；玳瑁使用底色与一种花斑色，三花增加第二种花斑色。可以点击色块选色或输入 HEX，独立调整眼睛、键盘外壳、普通键帽和点缀键帽；鼻梁白斑、倒 V 白脸、白胸、白袜可叠加在任意花纹上。内置金色渐层、灰棕重点加白、棕灰虎斑加白等搭配，也可收藏最多 24 套自定义配色。切换花纹或键盘样式会记住各自的自定义颜色与白斑，再切回来即可恢复；编辑器中的「撤销上次换装」可找回误选预设前的搭配。收藏入口位于编辑器顶部，同名收藏会更新原配色。编辑期间只改变预览，点击「保存并使用」后将外观、各样式记忆和收藏一起保存到当前宠物；取消不会修改桌面宠物。原有黑猫、暹罗及键盘选择兼容保留。

macOS 安装版请将 `PetNest.app` 放入「应用程序」或个人的 `~/Applications`，再开启键盘互动。之前启用过键盘互动的用户升级后，若组件尚未授权，宠物旁会出现一次「键盘互动已暂停」提醒。点击「查看授权步骤」会定位并高亮当前宠物的键盘互动区域。关闭提醒后也可以从「宠物与动作 → 我的宠物」进入。

点击 **打开「输入监控」**，在系统设置中开启 **PetNest Input**。旧版 PetNest 的授权不会自动转移。列表里没有 PetNest Input 时，把引导小窗中的橙色卡片拖到「输入监控」列表，再打开开关，无需点「＋」或在 Finder 里找文件。如果无法拖动，展开「拖不进去？查看其他方法」复制组件路径，点「＋」后按 ⇧⌘G，粘贴路径并按回车，再点「打开」。如系统提示，请选「退出并重新打开」。检测到连接后，引导小窗会自动关闭。未授权时仍可换装、转头、摸头和在页面内试按键。源码运行沿用进程内监听，授权对象可能显示为 Python 或终端。

Windows 使用原生输入钩子，无需单独授予输入监控权限；首次使用尚无键盘互动偏好的键盘猫时，默认开启「打字时陪我敲键盘」。已保存的开关设置会保留，手动关闭后切换宠物或重启也不会自动重开。macOS 及普通动作宠物的默认开关不变。高权限程序、安全输入和部分游戏可能限制全局输入，不能据此保证所有游戏兼容。

按键状态只在本地内存中驱动动作，不解码、保存或上传输入文本。切换宠物、停止监听和退出时清空状态。共用渲染和动作计算移植自 [KuroCat v1.2.1](https://github.com/chanke17/KuroCat/tree/073bc6d97c76a99db72a0eb103a2bd3245fe1ab1)，即 FatCat 补丁的基础版本，保留 MIT 许可与来源记录（`native/kurocat/NOTICE`）。当前支持内置换装，暂不支持导入 `.kurocat` 文件，也不安装 FatCat 的系统光标主题。程序只接受已知渲染类型和皮肤配置，不执行宠物包里的脚本。

两端源码运行、测试与打包均无需编译 Swift 渲染库；更新源码后需重新安装 `requirements-dev.txt`，使两端使用同一系列 PySide6（6.12.x）。`native/kurocat` 与 `tools/cat_native_reference.py` 仅保留为原版效果对照，不进入生产渲染路径；需要生成原版对照时才运行 `sh tools/build_keyboard_cat.sh`。源码运行时 macOS 可能把授权对象识别为 Python。建议本机验收使用独立应用：安装开发依赖后运行 `sh tools/build_macos_local.sh`，将 `dist/local-macos/PetNest.app` 放入「应用程序」再启动。此脚本按本机架构构建，使用本地临时签名；正式发布仍使用对应的发布构建与签名流程。

跨平台验证使用 `tools/render_cat_parity.py`：对 11 套搭配、3 种键盘和六种花纹的转头、敲键盘、多键踩踏、鼠标、摸头、睡觉、重置等场景生成 324 张确定性帧与动作状态。GitHub Actions 在真实 macOS/Windows runner 分别运行回归测试并生成结果，再比较动作状态与像素（只容许极小的光栅化误差）。`tests/fixtures/keyboard_cat` 保存已确认 Mac 版外观基准，防止两端一起退回旧的简化形象。

## 环境与安装

macOS 仍只分发一个主应用。构建时需要 Xcode 命令行工具。首次启用键盘互动会将内置组件安装到 `~/Library/Application Support/PetNest/Input/v1/PetNest Input.app`。正常升级只替换主应用，不覆盖已安装、通过校验的同版本组件。更新组件本身、删除组件或重置系统权限后可能需要重新授权。旧的 PetNest 输入监控权限可在确认新版正常后手动关闭。

组件不注册登录项，只在开启互动时运行。普通宠物只接收活动标记，键盘猫另接收短时按键和鼠标按钮状态。数据通过私有本机连接传递，不解析输入文本、不落盘、不上传。关闭互动或退出应用会断开连接。卸载时可以在「输入监控」移除 PetNest Input，退出 PetNest 后删除上述 Input 目录。若组件校验失败，先退出应用，将 Input 目录移走并重启，从随包副本恢复。

需要 Python 3.12+。无需 Qt Creator、完整 Qt SDK、Node.js 或 C++ 编译器。

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -r requirements-dev.txt
pip install -e .
python -m petnest
```

也可以双击或在命令行运行：

```powershell
.\run.bat
```

macOS：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install -r requirements-dev.txt
pip install -e .
python -m petnest
```

```bash
chmod +x run.sh build_macos.sh
./run.sh
```

安装完整性检查不创建 GUI：

```bash
python -m petnest --check
```

## 自动更新

「设置 → 应用与更新 → 自动更新」默认开启。启动后和每 30 分钟在后台检查一次。关闭后仍可手动检查。首次部署需让各台设备安装支持自动更新的版本。

- **模型价格与排名** 在 `src/petnest/core/codex-pricing.json` 中维护。每个模型的 `credits` 和 `usd` 依次为每百万普通输入、缓存输入、输出 Token 的单价，`fast` 和 `ultrafast` 为订阅排名倍率。更新时保留历史模型，递增整数 `version` 并填写 `reviewed`。源码版可以先在本地点击「检查费率和资源」验证。将该文件发布至公开仓库 `hhhhhhxq/PetNest` 的 `main` 分支后，客户端自动读取新版并刷新用量。离线或校验失败时保留原价格。更正已发价格时用更高版本号重新发布。历史逐次费用保留记录时的价格。
- **资源与宠物** 通过原有资源目录和宠物商店更新。仅替换已领养、原始 ZIP 仍在缓存且本地内容未改动的商店宠物。编辑期间或下班提醒占用时跳过，载入失败自动恢复。自制宠物和本地修改保持原样。
- **程序升级** 仅安装包版自动下载本项目 GitHub Releases 的匹配版本。下载校验完成后，等待设置、对话框和便签关闭再安装。安装前再次核对 SHA-256。Windows 仍可能弹出管理员确认。取消或失败后同一安装包不会反复触发自动重启，可在设置中手动重试。源码版不会自动修改 Git 工作区。

发布程序时，统一 Python、`pyproject.toml` 和 Inno Setup 的版本号，准备 `docs/release-notes-<版本>.txt`。运行各平台打包脚本，把下列文件一起附到同一个 `v<版本>` 正式 GitHub Release，待附件齐全后再设为最新版本。每台电脑只读取对应平台的清单。

| 平台 | 安装包 | 清单 |
| --- | --- | --- |
| Windows x64 | `dist/installer/PetNest-Setup-<版本>.exe` | `app-update.json` |
| macOS Apple Silicon | `dist/release/PetNest-macOS-arm64-<版本>.zip` | `app-update-macos-arm64.json` |

## Tibo 动态

在托盘选择「Tibo 动态…」即可查看，无需解锁「Codex 用量」或登录 X。窗口按发布时间倒序列出收录的帖子和回复，每页 6 条，默认展开原文和来源提供的中文翻译。顶部显示美西时间，帖子和获取时间使用北京时间。可以搜索原文或译文、跳页、点击「Tibo X」查看原帖和多媒体，也可以从「更多历史」打开[按天整理的公开档案](https://tiboreset.com/zh/X-posts)。

数据来自 [codex-reset.com](https://codex-reset.com/)、[Codex 雷达站](https://codexradar.com/#tibo) 和 [Codex Reset News 的历史接口](https://www.codexreset-news.com/developers?lang=zh)。PetNest 按 X 帖子编号合并去重，不按主题筛选，也不判断额度是否重置。公开来源可能有延迟、遗漏或译文缺失，窗口中的条数仅代表本机已收录的记录。

首次打开时先显示近期动态，再分批加载历史。记录保存在用户设置目录的 `tibo-updates.json`。重新打开时，距离上次成功获取已满 10 分钟会重新拉取，也可手动刷新。获取失败时仍可阅读已有记录。搜索在本机完成，请求不包含 Codex 账号或会话数据。

## Codex 用量与账号区分

在系统托盘中选择「Codex 用量…」即可打开面板。PetNest 通过本机已安装的 Codex app-server 读取当前登录账号的账号类型、套餐、滚动额度窗口和 Token 汇总；不直接读取或保存 Codex 的认证文件。

账号下方显示可用重置卡数量、各张卡的本地到期时间和 Credits 余额。悬停可查看余额原值。历史和局域网视图标明记录时间，同一账号、同一周期只采用最新一份带余额信息的快照。旧版设备显示“未同步”，需要在登录该账号的电脑上更新并刷新。面板只供查看，使用重置卡需前往 Codex 官方客户端。

打开「Codex 用量 → 个人用量」可查看当前所选账号和周期内观察到的 Credits 扣减。首次同步建立余额基线，此前的个人消耗无法追溯。解锁用量入口后，桌宠运行期间每 5 分钟、手动刷新和局域网同步时记录一次。选择设备点「指定使用人」，同一账号下指定相同姓名的多台设备合并统计。名字仅保存在本机，对该设备的所有已记录周期生效。多人共用同一台电脑时无法自动区分。

每次账号余额下降只计一次，余额增加不冲减历史用量。按两次观测之间各设备新增的模型权重分摊，权重缺失时统一按新增 Token 分摊。设备采样不同步时按时间重叠比例估算。缺少同期活动或两次余额观测相隔超过 15 分钟时，扣减列为“未归属”。数据来自已知设备，其他产品同时消费、充值、额度过期和离线设备都可能造成偏差。最近 90 天的观测保存在设置目录的 `codex-credits.sqlite3`，不会额外发送姓名或逐次观测记录。

本机 Token 从 Codex 会话中的 `token_count` 事件累加，并用当前账号额度窗口的重置时间做匹配，避免在普通切换账号或进入新周期时混入旧记录。当额度重置时，当前周期从新窗口重新计算；已过期周期会从本机日志补算并归档。面板的「周期」下拉框可查看当前周期和各个往期快照；局域网设备的往期数据为该周期最后一次同步到的快照。

历史以“账号 + 额度重置时间”分区保存，账号键为邮箱 SHA-256 摘要的前 24 个十六进制字符，界面和历史文件中只出现脱敏邮箱。切换账号后刷新，账号下拉框会分开展示当前账号和其他账号。

Codex 对输入、缓存输入、输出和不同模型采用不同用量权重，不能用总 Token 直接等比换算周额度；本地 app-server 的滚动窗口只返回账号级的已用百分比。因此面板可精确显示本机 Token，但“本机消耗额度”显示的是本机请求期间观察到的账号已用百分比变化。如果同一账号同时在其他电脑使用，这个百分比变化无法精确拆分到单台电脑。

多台电脑在局域网内互相发现，或在「Codex 用量」中点击「连接电脑…」、从托盘「互动…」→「连接电脑 IP」完成定向握手后，双方都会立即互换各自当前账号的本机 Token 快照；连接保持期间每 5 分钟重新同步，在用量面板手动刷新也会触发同步。接收方无需登录过对方的账号：局域网出现的新账号也会加入账号下拉框，并标注为“局域网 / 本机未登录”。不同账号和额度周期分别存放，排名时只组合当前所选账号、周期一致的数据，不会重复累加。

用量面板的「同账号设备用量排名（预估）」优先按已知模型、Token 分类和速度参考权重分摊账号已用额度；权重不足时才回退 Token 比例。这只是已知设备之间的估算，不代表 Codex 官方的单机归因，也无法确定未同步设备的占用。速度按日志用量事件区分标准、快速、极快和未知；旧版设备只有快速与极快合计，会明确标注未细分。切换顶部「账号」或「周期」会切换相应排名。

在「Codex 用量」刷新当前账号后，可以将本次全部待归属记录补登到本机，或选择同账号、本周期已同步的设备。确认前请核对设备和数量，不同电脑之间无法识别重复的原始日志。「撤销上次补登」可撤销最近一次指定给其他设备的补登。补登只影响 PetNest 的用量显示，不改变官方额度和 Credits 扣减记录。

设备补登的目标设备 ID、名称和用量汇总由补登方随局域网快照直接同步给同账号同周期的设备。逐条事件标识仅保存在补登方本机。接收方保留各来源的最新快照，计算排名时合并，收到重复快照不会累加。撤销在下次同步后生效。各设备需分别与补登方同步，旧版客户端会忽略补登汇总。

「各设备模型明细」优先按每条可确认的日志用量记录，结合速度设置和单次输入长度计算 API 参考美元；GPT-6.3 Astra、GPT-6.2、GPT-6.1 和受支持的 GPT-6 模型按官网对应速率计算，超过 272,000 输入 Token 按长上下文处理。旧版设备即使没有逐次明细，只要有模型和分类 Token 汇总，也会显示标注为“粗估”的金额：若缺少模型分类，按设备 Token 分类比例分配；再按设备的标准及快速／极快回合比例折算，假设该比例适用于各模型的 Token，快速／极快合并按快速单价，未知速度及无法确认快速费率时按标准；统一假设短上下文，缓存写入按普通输入计价。逐次费用只有部分可计算时仍标为“部分”。参考值不是实际 API 或订阅账单，也不包含工具费、区域加价等；速度设置不一定等于服务端计费档位。升级设备后才能同步更细的逐次汇总。[OpenAI API 价格表](https://developers.openai.com/api/docs/pricing)

设备快照会一并同步本机日志扫描状态、已扫描文件数和读取失败数。没有匹配记录时界面显示原因，不再把“未发现会话文件”“日志不可读”“当前账号/周期无匹配事件”或旧版未知状态统一表现成确定的 `0 Token`。Codex 会话日志本身不包含账号 ID，PetNest 只能用额度类型和重置时间关联账号周期；普通账号切换可被分开，但重置时间极近的两个账号仍可能存在歧义，界面会明确提示这一关联依据。

局域网包只包含账号哈希、脱敏账号名、套餐、账号已用百分比、重置卡数量和到期时间、Credits 余额和不限量标记、设备 ID/显示名、额度周期、分类 Token 计数、模型汇总、速度模式计数、推理强度计数、API 参考费用汇总和日志扫描诊断，不包含重置卡 ID、原始邮箱、提示词、回复、会话文件、文件路径或认证凭据。为遵守 UDP 大小限制，模型很多时会省略部分费用明细并标为未知，不影响原始 Token 汇总。每次收到的有效快照都会按账号、额度周期和设备 ID 写入本机 `codex-usage-history-devices.json`，重启后仍可读取，旧周期不会被新周期覆盖。该通道复用 UDP `18487`，不提供端到端加密；只应在可信局域网内使用。自动发现的临时设备会在重启后重新发现；手动验证成功的局域网伙伴会保存到 `known-lan-peers.json`，以后启动时自动定向重连。

Windows 下会依次尝试 ChatGPT/Codex 安装目录、`codex.exe`、`codex.cmd` 和 `codex`。若 Microsoft Store 的受保护可执行文件拒绝访问，会自动继续尝试后续候选；批处理启动器通过系统命令处理器运行。

## 测试与开发工具

```bash
python -m pytest -q
python -m compileall src tools
python tools/validate_pet.py pets/sample_pet
python tools/create_sample_pet.py pets/sample_pet
python tools/preview_animation.py pets/sample_pet idle
python tools/normalize_frames.py input_frames output_frames --width 256 --height 256 --align bottom --dry-run
python tools/import_spritesheet.py path/to/spritesheet.webp --pet-id my_codex_pet
```

`normalize_frames.py` 默认输出到新目录并连续编号，保留透明背景，不覆盖源帧。`preview_animation.py` 仅打开动作预览窗口，不启动完整桌宠。

## 宠物包

一个目录式宠物包至少需要 `pet.json` 和 `animations/idle/*.png`。所有帧必须是同一尺寸的 RGBA PNG；路径必须位于宠物包目录内，不能使用 `../` 逃逸。

```text
pets/my_pet/
├─ pet.json
├─ preview.png
├─ items/
│  └─ feather.png
└─ animations/
   ├─ idle/001.png
   └─ wave/001.png
```

`pet.json` 的关键字段如下：

| 字段 | 说明 |
| --- | --- |
| `schema_version` | 当前必须为 `1`。 |
| `id`、`name`、`version` | 宠物包身份信息。 |
| `canvas.width`、`canvas.height` | 所有帧统一画布大小。 |
| `display` | 默认/最小/最大缩放和 alpha 命中阈值。 |
| `animations` | 动作名到 `path`、`fps`、`loop`、`next`、`priority`、`interruptible` 的映射；可选 `frame_durations_ms`（每帧毫秒数）和 `speed_multiplier`。 |
| `bindings` | 事件到动作的映射，例如 `mouse.click` → `click`。 |
| `interaction_items` | 可选的无语义互动道具列表；每项提供包内唯一的 `id`、显示用 `label` 和包内 RGBA PNG `icon`。 |
| `fallbacks` | 动作缺失时按顺序尝试的替代动作，不能形成循环。 |

新增动作只需把 PNG 帧放在新目录，并在 `animations` 中增加定义；如要由事件触发，再在 `bindings` 中增加映射。下面的完整示例把普通宠物动作 `wave` 同时绑定到鼠标点击和互动道具 `feather`：

```json
{
  "schema_version": 1,
  "id": "my_pet",
  "name": "My Pet",
  "version": "1.0.0",
  "canvas": {
    "width": 256,
    "height": 256
  },
  "display": {
    "default_scale": 1.0,
    "min_scale": 0.5,
    "max_scale": 2.0,
    "alpha_hit_test_threshold": 8
  },
  "animations": {
    "idle": {
      "path": "animations/idle",
      "scope": "pet",
      "fps": 8,
      "loop": true,
      "priority": 10,
      "interruptible": true
    },
    "wave": {
      "path": "animations/wave",
      "scope": "pet",
      "fps": 8,
      "loop": false,
      "next": "idle",
      "priority": 50,
      "interruptible": true
    }
  },
  "interaction_items": [
    {
      "id": "feather",
      "label": "羽毛棒",
      "icon": "items/feather.png"
    }
  ],
  "bindings": {
    "mouse.click": "wave",
    "interaction.item.feather": "wave"
  },
  "fallbacks": {
    "wave": ["idle"]
  }
}
```

道具 ID 只是宠物包内的稳定标识，不代表食物、水、厕所或任何其他固定类别。同一个 ID 应触发什么效果完全由宠物作者决定，可以通过 `interaction.item.<id>` 绑定到 `animations` 中任意普通 `scope=pet` 动作。运行时只显示图标资源通过校验、且绑定能够解析到 `scope=pet` 动作的道具；如果当前宠物没有任何有效道具，悬停 launcher 和右键入口都不会显示。

互动时，将鼠标悬停在宠物上会出现显式的道具盒入口；点击入口展开道具盒，然后按住某个道具，把它拖到宠物帧的非透明区域即可触发。这不是长按宠物，也不是拖着宠物来选择道具。跟随模式开启或“鼠标交互”关闭时，道具互动不可用。

`interaction_items` 的约束如下：

- 最多读取 8 项；超出部分会被忽略并产生 warning。
- `id` 在包内必须唯一，长度为 1–64，只允许小写字母、数字、`_`、`-`，且首字符必须是小写字母或数字。
- `label` 去除首尾空白后的长度必须为 1–40 个字符。
- `icon` 必须是包内相对路径，文件扩展名和实际内容都必须是 PNG，必须带 alpha 通道，且宽、高均不能超过 512 像素。
- 单项资源无效时只产生 warning 并隔离该项，不会使整个宠物包校验失败。

替换图片后使用托盘中的“重新加载当前宠物”，或重启应用。将验证通过的包放入 `pets/` 后即可在托盘“切换宠物”菜单选择。

可从示例开始：

```bash
python tools/create_sample_pet.py pets/my_pet
python tools/validate_pet.py pets/my_pet
```

## 宠物与动作交换中心

在托盘的「宠物与动作…」中可以完成三类操作：

- **导出动作分享包**：选择宠物后会列出它的全部动作，包括普通动作和全屏动作；可搜索、按类型筛选、多选、预览，再自动生成一个 ZIP。逐帧时长会随动作一起导出；「同时分享相关绑定」默认关闭，避免影响接收方已有快捷键。
- **导入动作**：可直接选择别人分享的动作 ZIP、完整宠物文件夹/ZIP，或历史版下班动画包。完整宠物来源会列出其中的动作，用户只勾选需要的部分即可。动作冲突可逐项选择「替换」「重命名」或「跳过」，不需要编辑任何 JSON。
- **导入宠物**：完整宠物文件夹或 ZIP 会自动识别，外层文件夹名和 ZIP 文件名都没有要求；新增或更新同 ID 宠物时，更新默认先生成备份再整包替换，也可以勾选保留本地独有动作。透明精灵图仍可在同一窗口中导入，继续使用现有的尺寸检测、动作映射、帧选择和时长编辑能力。

更新或安装会先在临时目录校验，失败时不会留下半成品。当前宠物正在显示下班提醒时，交换中心会暂时锁定该宠物的资源；关闭提醒后即可继续。旧版下班动画包会自动转换成两个必需全屏动作，并可额外提供 `work_finish_lie_loop` 躺下循环；未提供循环素材时仍停在躺下过渡的最后一帧。

分享时直接把页面生成的 ZIP 发给别人即可；接收方不需要知道包内文件名，也不需要手写清单文件。

## 宠物商店

在托盘的「宠物与动作…」窗口中选择「宠物商店」，可以浏览由 PetNest 维护的官方精选完整宠物包。首页提供推荐位、名称／作者／标签搜索和标签筛选；卡片会直接标注「已领养」「可更新」或「本地已有」。进入详情后会按需下载一张轻量 `idle` 预览精灵图，不会为了预览提前下载完整宠物。

- 「领养」会下载完整 ZIP，核对目录声明的大小和 SHA-256，再复用现有宠物包校验、备份和原子安装流程。
- 商店不显示也不要求发布者维护版本号；本机记录成功安装时的 ZIP 摘要，远程摘要变化时显示「可更新」。页面显示的是资源最后更新时间。
- 新领养完成后只刷新宠物库，不会自动切换当前宠物；切换、停用或删除继续由现有宠物库负责。
- 更新当前正在使用的宠物时会原位重新加载；如果运行时拒绝新包，应用会自动回滚安装结果。
- 网络不可用时会继续展示最后一份校验成功的商店目录并标注「离线内容」；首次使用且没有缓存时显示错误和重试入口。

商店目录、封面、预览和 ZIP 存放在私有 `petnest-resources` 仓库，通过 Cloudflare Worker 的独立白名单接口下发。GitHub Token 只存在于 Worker Secret；客户端不保存仓库凭据，也不能读取商品白名单之外的私有文件。

## 导入 Codex 精灵图

PetNest 的运行时始终读取 PNG 序列帧。为了方便使用现有素材，导入器会把一张 Codex 标准精灵图自动裁成独立 PNG 帧，再生成普通 PetNest 宠物包；运行时不会依赖 Codex 格式。

### 支持规则

- 只读取本机通过文件选择器或命令行指定的 PNG 或静态 WebP，不会上传、联网或复制到包目录以外的位置。
- 输入必须是原始透明 PNG 或静态 WebP，支持 `1536 × 1872`（`8×9`）和 `1536 × 2288`（`8×11`），每格均为 `192 × 208` 像素；动画 WebP 会被明确拒绝。
- 输入必须具有 alpha 通道。不要使用聊天截图、拼贴图、缩放后的图片或 JPG。
- 导入默认不覆盖同 ID 的已有宠物包；请改用新 ID，或先手动备份并移除旧包。

这是 Codex `8 × 9` / `8 × 11` 标准图集的行到 PetNest 动作的默认映射；两种格式的前 9 行通用，V2 额外保留两行环视方向。PetNest 会保留已选格位的默认逐帧时长；普通 PNG 序列帧宠物包不限制某一动作只能使用 6 或 8 帧。受固定图集的 8 列限制，单次导入的一行最多选择 8 格；需要更多帧时，可直接向动作目录添加 PNG 序列帧。对标准时长表范围外的手动格位，导入器会按该动作的 FPS 生成默认时长。导入后可直接编辑生成包的 `pet.json` 调整绑定、FPS、优先级或 fallback。

| 图集行 | 原动作 | 导入后的 PetNest 动作 | 说明 |
| --- | --- | --- | --- |
| 0 | idle | `idle` | 默认循环动画。 |
| 1 | running-right | `drag_right` | 向右拖动期间循环播放。 |
| 2 | running-left | `drag_left` | 向左拖动期间循环播放。 |
| 3 | waving | `click` | 单击时播放一次。 |
| 4 | jumping | `hover` | 鼠标悬停时循环播放。 |
| 5 | failed | `error` | 外部错误时播放一次。 |
| 6 | waiting | `waiting` | 等待状态循环。 |
| 7 | running | `working` | 工作状态循环。 |
| 8 | review | `review` | 任务成功后进入待查看状态。 |
| 9 | look directions A | `look_directions` 001–008 | V2 的 000°–157.5° 环视帧。 |
| 10 | look directions B | `look_directions` 009–016 | V2 的 180°–337.5° 环视帧。 |

标准图集没有独立的 `success` 行；生成的包会将 `agent.success` 绑定到 `review`，缺失时安全 fallback 到 `idle`。

### 从桌面界面导入

在系统托盘中右键 PetNest 图标，选择「导入精灵图…」。对话框会先显示上面的本地文件、尺寸和默认映射规则。选择 PNG 或静态 WebP、填写小写宠物 ID（例如 `codex_cat`）后，选择一种导入方式：

- **自动跳过无内容帧**（默认）：扫描每个格位的 alpha 像素，按从左到右的顺序导入所有非空格位；不会修改原图。
- **手动选择所需帧**：选择左侧动作后显示该行缩略图；有内容的格位会预选，也可以手动保留透明格位作为停顿帧。

点击「导入」后成功时会创建：

```text
pets/codex_cat/
├─ pet.json
├─ preview.png
└─ animations/
   ├─ idle/001.png ... （数量由选择的格位决定）
   ├─ drag/001.png ... （数量由选择的格位决定）
   └─ ...
```

PetNest 会重新扫描并自动切换到这个宠物。

### 调整动作时长

在系统托盘中选择「编辑动画时长…」。列表会说明每个动作在什么时机展示、帧数、当前播放方式和实际总时长。选择一个动作后，再明确选择一种互斥方式：

- **按总时长播放**：输入目标总时长（毫秒）；数值越小，播放越快，原有帧间节奏保持不变。
- **手动编辑每帧时长**：逐帧填写毫秒数；此模式会忽略总时长缩放，表格合计即为实际总时长。

保存后 PetNest 会自动重载当前宠物，并通过托盘提示已应用的动作、方式和时长；不需要手动点击「重新加载当前宠物」。时长设置会写入当前宠物包的 `pet.json`，因此连同整个宠物文件夹一起分享时会保留；不会修改 PNG 资源。

### 命令行导入

适合批处理或不启动桌宠时使用：

```powershell
python tools/import_spritesheet.py "C:\\assets\\codex-cat.png" --pet-id codex_cat --name "Codex Cat"
python tools/import_spritesheet.py "C:\\assets\\codex-cat.webp" --pet-id codex_webp_cat --name "Codex WebP Cat"
python tools/validate_pet.py pets/codex_cat
```

也可以用 `--pets-root` 指定其他宠物目录。宠物 ID 必须以小写字母开头，后续只允许小写字母、数字、`-` 或 `_`。

## 导入 Lottie 动效

PetNest 保留 Lottie JSON 作为源文件，但运行时优先播放导入生成的透明 PNG 缓存。这样动效可以保留原始文件便于以后重新生成，同时播放不需要每帧重新计算矢量路径；局域网互动只传递动效 ID，不传输 JSON 或图片。

命令行导入示例：

```powershell
python tools/import_lottie_effect.py "E:\assets\heart.json" `
  --effect-id heart-burst --effects-root effects --name "满天爱心"
```

生成的目录结构如下：

```text
effects/heart-burst/
├─ effect.json   # 动效 ID、尺寸、FPS、时长、帧数和 layer
├─ source.json   # 原始 Lottie 源文件
└─ frames/       # 运行时播放的 RGBA PNG 帧
```

导入过程会先写入临时目录，全部帧渲染并校验成功后才切换到最终目录；同 ID 默认不会覆盖已有动效，确认替换时才使用 `--overwrite`。当前使用 `rlottie-python`，安装依赖后即可在 Windows、macOS 和 Linux 上生成缓存。

`effect.json` 的 `layer` 可设为 `over`（盖在宠物上层，默认）或 `under`（显示在宠物下层）。例如：

```json
{"id":"heart-burst","frames":"frames","layer":"over"}
```

## 局域网互动入口

托盘菜单中的“局域网互动…”提供附近设备、昵称、快捷互动、短文字、动效和聊天。设备列表顶部的“局域网群聊”会把一条消息分别发送给发送当时已连接的所有附近设备；新加入的设备不会补收此前消息。群聊与每台设备的私聊记录分开显示，都可发送最多 2,000 字的文字、常用表情和图片。原图不会被修改；发送前会缩放至最长边 1,600 像素并转为不超过 1.5 MB 的 JPEG。聊天记录只保留在当前 PetNest 进程内，关闭后不保存。

“局域网预警组”是所有兼容客户端都认识的固定频道，没有群主、邀请或踢人机制。每台设备只能决定自己是否加入；加入后可参与组内聊天，并可从桌宠右键菜单选择“⚠ 发送危险预警”。发送前会列出在线接收人并要求二次确认。接收方只在桌宠所在屏幕显示约 1.5 秒、3 次峰值的红色半透明警示和发送者昵称，不播放声音、不抢焦点、不拦截鼠标。预警使用独立 UDP 消息和送达确认，不由聊天文字触发；重复包不会重复闪屏，发送频率也受到限制。旧版客户端没有预警组入口，仍可使用原有私聊、普通群聊和互动。

预警组内部按“开放预警池”工作：每台兼容客户端都持久化一份成员名单，设备建立连接时先比较名单摘要，只交换缺少或版本过期的成员记录。因此名单同步不是第一次连接时的一次性复制。A、D 在两个网段之间建立一次连接后，B 以后经 A 加入、E 以后经 D 加入，这些变化会在 A、D 下次连接时自动补偿传播；桥接一侧暂时离线也不会丢失变化。退出记录会保留版本，长期离线设备携带的旧“已加入”记录不能让成员重新出现。

互动页面分别显示“已加入”“在线”和“可发送”人数。名单中的离线成员继续显示；只有最近在线、完成直接身份与端点验证并且当前可达的成员才会成为聊天和预警收件人。从其他成员转发得到的 IP 只作为待验证线索，验证成功前不会直接发送消息。

应用默认开启局域网发现，也可在设置或互动页面关闭“允许附近设备发现我”。将鼠标悬停在附近设备上，可在 IP 下方查看对方握手时报告的 PetNest 客户端版本。旧版未报告时显示“未提供”，离线时显示“离线”。收到群聊时，桌宠旁默认显示带发送人名称的消息气泡；可在互动窗口关闭“群聊消息显示宠物气泡”，关闭后消息仍会正常接收并进入本次运行的群聊记录，私聊提示不受影响。该选项保存在本机。昵称保存在用户设置中；未设置时使用 `用户-短设备码`。快捷互动消息只携带类型、目标设备 ID、发送方名称和文字或动效 ID，不传输宠物图片、Lottie JSON 或 PNG 资源。动效接收端按本地同 ID 的 `effect.json` 播放，因此双方需要预先安装同名动效包。

发现、快捷互动、危险预警和 Codex 用量同步使用 UDP，聊天使用有长度分帧的 TCP，两者都使用固定数字端口 `18487`。自动发现会枚举本机所有有效 IPv4 接口，分别向有线、Wi-Fi 等接口的广播地址发送握手，同时保留 limited broadcast 兼容发送；它不会主动扫描整个地址段，也无法保证跨越 VLAN 或路由器发现其他子网。

如果两个设备处于不同网段、自动广播发现不到，可在互动窗口点击“连接电脑 IP”输入对方 IPv4。定向握手成功后会保存设备 ID、昵称和最近端点，并每 8 秒续期；应用重启后自动重新连接。保存伙伴离线时仍保留在列表中，可更新地址或忘记；更新地址必须重新验证原设备身份，不能把 DHCP 复用后的 IP 静默绑定给其他设备。两个网段之间必须允许路由互通，且双方防火墙需同时放行 UDP 和 TCP `18487`。接收端会核对已握手的设备 ID、IP 与端口，并限制消息大小、内容类型和单个设备的发送频率。局域网聊天和预警没有端到端加密，只应在可信办公网络使用，不要发送密码、令牌或其他敏感内容。

两个从未建立过任何联系、广播又互相隔离的网段仍然需要一个首次入口：任意一对设备输入一次 IP 即可。桥接建立后，后续成员不需要两两添加；每个已同步客户端都会保存名单和端点，并在成员重新上线后继续校对。该功能不依赖 Firebase、固定目录服务器、写死 IP 或临时协调者。

Windows 安装器会请求管理员权限并创建仅绑定 `PetNest.exe` 的 UDP/TCP `18487` 入站防火墙规则，默认只允许「专用网络」。安装页可选开启「公用网络」；不建议在咖啡店、机场等不可信网络中开启。若之后在公用网络启用局域网互动，而当前程序的规则没有完整放行，Windows 版会在桌宠旁显示不会自动消失的提醒，互动窗口也会保留警告条。点击“一键允许”会触发一次系统管理员确认，并只为当前 `PetNest.exe` 补齐 UDP/TCP `18487` 的专用、公用网络规则；取消后可以重试。macOS 没有 Windows 的专用/公用网络规则分类，因此不显示这项提醒。卸载时会删除 PetNest 创建的规则。若规则创建失败，程序本身仍可正常启动。

## Firebase 远程伙伴

互动窗口同时提供“远程伙伴”页。两台设备不需要位于同一局域网：一方复制自己的 10 位伙伴码，另一方点击“添加远程伙伴”并输入该码即可建立关系。快捷互动、文字和动效仍复用局域网互动的最小消息格式；Firebase 只中继互动类型、双方身份摘要、文字或动效 ID，不上传宠物图片与动效资源。未运行期间收到的消息会在下次启动时补收，消息最长保留 7 天。

远程伙伴默认保持开启，但只有找到有效 Firebase 配置后才会访问网络；未配置或连接失败不会影响局域网互动和桌宠的其他功能。客户端使用 Firebase Anonymous Auth，用户不需要注册、输入账号或看到登录页面。刷新令牌单独保存在用户配置目录的 `firebase-remote-credentials.json` 中，不写入普通设置或日志。Firebase Web API Key 不是服务账号密钥；禁止把 Admin SDK 凭据或服务账号 JSON 放进安装包。

部署自己的 Firebase 后端：

1. 在 Firebase 控制台启用 Authentication 的 Anonymous 登录，并创建 Realtime Database。
2. 在 `firebase/` 目录先运行 `firebase use --add` 选择项目，再运行 `firebase deploy --only database`，部署仓库提供的 `database.rules.json`。这些规则限制用户只能读取自己的账号节点，并校验配对请求和互动消息。
3. 在 Firebase 控制台下载原版 `google-services.json`，保持这个文件名不变。确认其中包含 `project_info/firebase_url`；如果没有，请先创建 Realtime Database，再重新下载。
4. 开发时把 `google-services.json` 放在项目根目录。该路径已加入 `.gitignore`，不要使用 `git add -f` 提交。Windows 和 macOS 打包脚本会在本地构建时自动把它放入安装包；已经安装的版本也可以直接从下列用户配置目录读取它。

用户配置目录分别为：

- Windows：`%APPDATA%\PetNest`
- macOS：`~/Library/Application Support/PetNest`
- Linux：`${XDG_CONFIG_HOME:-~/.config}/PetNest`

开发和自动部署环境也可在启动进程时提供 `PETNEST_FIREBASE_API_KEY` 与 `PETNEST_FIREBASE_DATABASE_URL` 环境变量。Firebase 客户端 API Key 只标识项目，不负责数据库授权；不要把服务账号、Admin SDK 私钥、FCM 服务端密钥等真正的 Secret 放入客户端或安装包。普通互动内容只受 HTTPS 传输保护，并非端到端加密；不要通过文字互动发送密码、令牌或其他敏感信息。

PetNest 会直接从原版 `google-services.json` 读取 `project_info/firebase_url`、`project_info/project_id` 和首个客户端的 `api_key/current_key`，不依赖 Gradle 插件。原来的简化版 `firebase.json` 仍兼容，可参考 `firebase/firebase.example.json`。配置优先级为：环境变量、用户目录 `firebase.json`、用户目录 `google-services.json`、安装包内或项目根目录的 `google-services.json`。

## 外部事件

在设置中启用外部事件接口（默认端口 `18486`）后，任何本机工具都可发送一行 JSON。服务只绑定 `127.0.0.1`，不接收局域网连接；请求大小、字段与速率均受限，端口占用不会使桌宠崩溃。

```powershell
python tools/emit_event.py agent.working --source codex
python tools/emit_event.py agent.success --source build
python tools/emit_event.py agent.error --source script
```

消息格式：

```json
{"event":"agent.working","source":"codex","payload":{"task":"build"}}
```

`payload` 不会被 PetNest 默认显示或写入日志；建议只传递非敏感状态信息。

## 系统空闲动作

PetNest 默认启用「系统空闲动作」，每秒通过系统接口读取最后一次鼠标或键盘输入的时间差；它不会记录按键、鼠标位置或任何输入内容。默认规则是：20 秒无操作触发 `bored`，35 秒无操作触发 `sleep`，恢复系统输入触发一次 `wake`。

宠物包可在 `animations` 中提供 `bored`、`sleep`、`wake` 动作；缺少其中任何资源时会安全回退到 `idle`。该功能在 Windows 使用全系统空闲时间，不限于宠物窗口；其他平台暂不支持时不会影响桌宠正常运行。

## 打包

Windows 使用 PyInstaller `--onedir` 生成应用目录，再用 Inno Setup 生成带版本号的 `PetNest-Setup-<version>.exe`。构建机需要先安装 Inno Setup 6；Windows 必须在 Windows 上构建，macOS 必须在 macOS 上构建；PyInstaller 不支持可靠的跨平台交叉打包。

```powershell
.\build_windows.bat
```

完成后安装包位于 `dist\installer\PetNest-Setup-<version>.exe`。安装向导可选择程序安装目录，并提供“将宠物库保存到自定义位置”的可选高级项；默认宠物库位于 `%LOCALAPPDATA%\PetNest\pets`。Windows 和 macOS 安装包版可以在设置页通过“检查程序更新”手动安装 GitHub Release 中的新版本。

```bash
./build_macos.sh
```

macOS 正式版仅发布 Apple Silicon 更新包，请使用 arm64 Python 构建。安装包使用 ad-hoc 签名。面向陌生用户免提示分发仍需要 Apple Developer ID 签名和公证。

## 隐私与日志

PetNest 只在用户配置目录保存宠物 ID、窗口位置和显示偏好；日志写入用户日志目录并轮转。不会记录键盘内容、文件内容、窗口标题、完整命令、Agent 对话或外部事件 payload。外部服务仅在用户启用时启动。

便签本内容单独保存在同一用户配置目录的 `quick-notebook.json`，不会上传或写入日志。第一版不提供搜索、云同步、团队共享、图片或附件。

## 许可证

本项目采用 [MIT License](LICENSE)。
