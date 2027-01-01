> [English](../../README.md) · [繁體中文](README.zh-TW.md) · 简体中文 (Beta) · [日本語](README.ja.md) (Beta)
>
> 本译文与英文版说法不一致时，以英文版为准。链接的文档目前只有英文。Beta 表示还没有母语者审阅过。

# Avalon

Avalon 用 Claude Code 把一长串小的代码改动一件一件做完。每个改动都要先通过你的测试，再由另一个 AI 会话审查，两关都过了才会 merge。

![一张卡的流程：实现、范围检查、你的测试、另一个 AI 会话审查、merge，再跑一次你的测试。最后一次没通过，就撤销这次 merge。](../images/card-path.svg)

**早期实验阶段，为 Linux 设计，在 macOS 上只有一部分能用。** 从安装到 merge 的整条路径用假模型测试过，还没有在干净的机器上用付费模型跑过。写代码和跑测试都在沙箱里，但**沙箱仍读得到你的一部分文件**（Bubblewrap 不能用时，AI 不会写代码，测试则在没有沙箱的情况下照跑），所以请用一台坏了、泄露了都不心疼的机器或账号来试。[它不保护什么](../security-model.md) · [全部限制](../limits.md)

```sh
git clone https://github.com/Arthur505024/avalon.git avalon && cd avalon
sh install.sh             # 只写入主目录，不用 sudo；会启动四个用户服务。加上 --dry-run 可以先看每一步
avalon setup --demo       # 检查你的 AI 工具，询问两种语言，然后在示例项目里排进一张小卡
```

如果找不到 `avalon` 命令，请使用安装程序打印出的完整路径。

这张演示卡会调用模型两次，至少需要八分钟：调度器每分钟运行一次，一次只让卡前进一步。
`avalon uninstall` 会移除程序和服务。设置和日志会保留（加上 `--purge` 才会一并删除），但**你的卡片列表会被删掉**。

## AI 做错了会怎样

下面是在全新安装上试出来的：负责实现的是故意捣乱的假模型，负责审查的是什么都放行的假模型。所以这张表就是代码本身现在拦得住、拦不住的情况：

| 负责实现的 AI… | 结果 |
|---|---|
| 删掉 `tests/` 里的 Python 测试 | **退回**，并指出是哪个测试 |
| 弄坏你的某个测试 | **退回**。用完最后一轮还是不行，卡就搁置，不会 merge |
| 在自己的分支上通过，merge 之后才失败 | **撤销这次 merge。** 等 `main` 又有别的新 commit，Avalon 会把同一份改动再试，最多两次，所以你的分支可能坏掉又恢复不止一次 |
| 改了卡片没有允许的文件 | 测试和审查都通过的话，**照样 merge**。卡片摘要会列出这个文件。文件列表是给小卡用的指引，不是一堵墙 |
| 删掉 Go、TypeScript 或其他语言的测试 | 只要你的测试命令仍然通过，**照样 merge** |
| 把已知格式的 API 密钥、token 或私钥写进代码 | **在运行测试之前就搁置。** 消息只写文件名和类型，不会写出内容。很短的密码，或它不认识的格式，仍然会通过 |

真正的审查者可能会多发现一些问题。它是另一个 AI 会话；如果你接入了别家厂商，就由别家来审。它能降低风险，但不保证任何事。

## 你要写什么

你要写的是一张卡：一个小的 JSON 文件，里面有通俗的说明和一份合约。合约就是程序会检查的部分：

```json
"contract": {
  "allowed_paths": ["shop/cart.py", "tests/test_cart.py"],
  "max_diff_lines": 30,
  "done_when": "total([100], 0.1) returns 90.0 and a test covers it",
  "verify": "python3 -m unittest passes and includes a discount test"
}
```

文件路径、改动行数、测试有没有变少，由程序检查。`done_when` 和 `verify` 是写给实现者看的文字，审查者也会看 `done_when`。真正执行的是你为项目设置的测试命令。
卡片还需要一段给人看的简短说明，所以只改一行的话，写卡并不划算。完整并且实际跑过的例子：[card.json](../examples/card.json)。
`avalon plan -f card.json` 检查卡片，`avalon apply -f card.json` 放进队列，`avalon get quests` 查看它走到了哪里。

## 要花多少

Avalon 不收费，也不需要注册账号。它用的是你自己的额度：每张卡至少调用模型两次，检查没通过就更多。订阅额度快用完时，它会先不开新卡。
**使用 API 密钥时，它看不到额度，也没有花费上限：请到厂商那边设置上限。** 新装好之后放着不管，不会调用任何模型，因为所有自动化一开始都是关闭的。
Avalon 不会回传使用数据。

更多：[花费与额度](../costs-and-quota.md) · [各厂商条款怎么看待自动化，以及我们阅读的日期](../questions.md#is-this-allowed-by-the-vendors)

## 需要什么

- 带 systemd 的 Linux、Git、Python 3.11 或更高版本，以及 [Bubblewrap](https://github.com/containers/bubblewrap)。不需要用 `pip` 安装任何东西。较新的 Ubuntu 默认会拦住 Bubblewrap，需要先放行：见[故障排查](../troubleshooting.md)。在 macOS（12.3 或更高版本）上只需要 Git 和 Python，不需要 systemd 和 Bubblewrap，但请先读 [macOS 沙箱](../macos.md)（英文）。
- 已经登录的 Claude Code，并且 `claude` 要在 `~/.local/bin` 或系统目录里。后台服务看不到只有你的 shell 才能找到的工具，例如用 `nvm` 安装的。
- 一个 Git 项目，并且一条命令就能跑完测试。**使用 `unittest` 的 Python 项目最合适。** 其他语言 Avalon 只看得到退出码，也还没有任何一种从头到尾试过。

WSL2 没有测试过。在 macOS 上，只有 Claude 能写代码，而且在[沙箱](../macos.md)里写；你的测试则没有沙箱。这个沙箱的自检在 GitHub 的 macOS 15 和 26 机器上，试过的都挡住了，但还没有真正的 Claude 任务在 Mac 的沙箱里跑过。新安装的环境里，Codex 还不能接卡，Gemini 和 Grok 没有测试过。运行 `avalon open`，就能在同一台机器的浏览器里打开任务板。
`heavy` 卡（由模型拆成几张子卡）用于你自己的项目还很新，请先从 `dev` 开始。部分消息仍是繁体中文，有些时间以 UTC+8 显示。

## 真的靠得住吗

目前只有一台服务器的数字，就是维护者自己的那台，用的是几家厂商的付费模型。2026 年 12 月 4 日到 24 日，它 merge 了 443 张卡，除了一张以外，改的都是 Avalon 自己。

| | |
|---|---|
| 从头到尾没有搁置过就 merge | 443 张中的 303 张 |
| 至少被审查退回一次 | 198 |
| 因为删了测试被退回 | 19 |
| merge 之后又撤销 | 15 |
| 由维护者或代他操作的 agent 手动续跑的次数 | 至少 139 |

也就是说，大约每三张卡就有一张至少搁置过一次，它并不是完全不用人管。这是一份代码、一个人操作的结果，还没有其他人的数字。

## 什么时候该用别的

- 你想边看边指挥 agent 干活：直接用你的 AI 编程工具，或者用 [Claude Squad](https://github.com/smtg-ai/claude-squad) 这类会话管理工具；
- 你想在 Kubernetes 上运行 agent，由它们开 pull request：[Optio](https://github.com/jonwiggins/optio) 就是为此而做的；
- 你的项目没有信得过的测试，或者代码不能发给 AI 厂商；
- 你需要隔离恶意代码。Avalon 不是安全边界。

## 接着读

| 我想… | |
|---|---|
| 问尖锐一点的问题 | [问与答](../questions.md) |
| 看它由哪些部分组成，附文件名 | [工作原理](../how-it-works.md) |
| 知道 agent 在我的机器上读得到什么 | [安全模型](../security-model.md) |
| 用在自己的项目上 | [你的项目](../your-project.md) |
| 用示例数据看看任务板 | [演示模式](../demo-mode.md) |
| 解决问题 | [故障排查](../troubleshooting.md) |

## 关于这个项目

做什么由一位维护者决定，代码由 AI agent 通过 Avalon 自己写出来。目前还不接受代码贡献，但欢迎[报告问题和提出想法](../../CONTRIBUTING.md)。
第一个可以正式使用的版本计划在 2027 年 1 月推出。想收到通知，请在 GitHub 上这个项目页面的上方选择 **Watch → Custom → Releases**。

用程序操作各家 AI 工具时，请遵守该厂商的条款。Avalon 与这些厂商都没有关系。

[Apache License 2.0](../../LICENSE)
