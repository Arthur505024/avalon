> [English](../../README.md) · 繁體中文 · [简体中文](README.zh-CN.md) (Beta) · [日本語](README.ja.md) (Beta)
>
> 這份翻譯和英文版說法不同時，以英文版為準。連結的文件目前只有英文。

# Avalon

Avalon 會用 Claude Code 把一長串小的程式修改一件一件做完。每件修改都要先通過你的測試，再由另一個 AI 對話審查，兩關都過了才會 merge。

![一張卡的流程：實作、範圍檢查、你的測試、另一個 AI 對話審查、merge，再跑一次你的測試。最後一次沒過，就撤銷這次 merge。](../images/card-path.svg)

**早期實驗階段，為 Linux 設計，在 macOS 上只有一部分能用。** 從安裝到 merge 的整條路用假模型測過，還沒有在乾淨的機器上用付費模型跑過。寫程式和跑測試都在沙盒裡，但**沙盒仍讀得到你的一部分檔案**（Bubblewrap 不能用時，AI 不會寫程式，測試則在沒有沙盒的情況下照跑），所以請用一台壞了、外洩了都不心疼的機器或帳號來試。[它不保護什麼](../security-model.md) · [所有限制](../limits.md)

```sh
git clone https://github.com/Arthur505024/avalon.git avalon && cd avalon
sh install.sh             # 只寫進家目錄，不用 sudo；會啟動四個使用者服務。加上 --dry-run 可以先看每一步
avalon setup --demo       # 檢查你的 AI 工具，問兩種語言，然後在範例專案裡排進一張小卡
```

如果找不到 `avalon` 指令，請用安裝程式印出的完整路徑。

這張示範卡會呼叫模型兩次，至少要八分鐘：排程器每分鐘跑一次，一次只讓卡往前走一步。
`avalon uninstall` 會移除程式和服務。設定和紀錄會留著（加上 `--purge` 才會一起刪），但**你的卡片清單會被刪掉**。

## AI 做錯的時候會怎樣

下面是在全新安裝上試出來的：實作的是故意搗亂的假模型，審查的是什麼都放行的假模型。所以這張表就是程式碼本身現在擋得住、擋不住的事：

| 實作的 AI… | 結果 |
|---|---|
| 刪掉 `tests/` 裡的 Python 測試 | **退回**，並指出是哪個測試 |
| 弄壞你的某個測試 | **退回**。用完最後一輪還是不行，卡就擱置，不會 merge |
| 在自己的分支上通過，merge 之後才失敗 | **撤銷這次 merge。** 等 `main` 又有別的新 commit，Avalon 會把同一份修改再試，最多兩次，所以你的分支可能壞掉又恢復不只一次 |
| 改了卡片沒允許的檔案 | 測試和審查都過的話，**照樣 merge**。卡片摘要會列出這個檔案。檔案清單是給小卡用的指引，不是一道牆 |
| 刪掉 Go、TypeScript 或其他語言的測試 | 只要你的測試指令還是通過，**照樣 merge** |
| 把已知格式的 API 金鑰、token 或私鑰寫進程式 | **在跑測試之前就擱置。** 訊息只寫檔名和類型，不會寫出內容。很短的密碼，或它不認得的格式，還是會通過 |

真正的審查者可能會多抓到一些。它是另一個 AI 對話；如果你接了別家廠商，就由別家來審。它能降低風險，但不保證任何事。

## 你要寫什麼

你要寫的是一張卡：一個小小的 JSON 檔，裡面有白話說明和一份合約。合約就是程式會檢查的部分：

```json
"contract": {
  "allowed_paths": ["shop/cart.py", "tests/test_cart.py"],
  "max_diff_lines": 30,
  "done_when": "total([100], 0.1) returns 90.0 and a test covers it",
  "verify": "python3 -m unittest passes and includes a discount test"
}
```

檔案路徑、修改行數、有沒有少掉測試，由程式檢查。`done_when` 和 `verify` 是寫給實作者看的文字，審查者也會看 `done_when`。真正執行的是你專案設定的測試指令。
卡片還需要一段給人看的簡短說明，所以只改一行的話，寫卡並不划算。完整而且實際跑過的例子：[card.json](../examples/card.json)。
`avalon plan -f card.json` 檢查卡片，`avalon apply -f card.json` 排進佇列，`avalon get quests` 看它走到哪裡。

## 要花多少

Avalon 不收費，也不用註冊帳號。它用的是你自己的額度：每張卡至少呼叫模型兩次，檢查沒過就更多。訂閱額度快用完時，它會先不開新卡。
**用 API 金鑰的話，它看不到額度，也沒有花費上限：請到廠商那邊設上限。** 新裝好之後放著不管，不會呼叫任何模型，因為所有自動化一開始都是關著的。
Avalon 不會回傳使用資料。

更多：[花費與額度](../costs-and-quota.md) · [各廠商條款怎麼看自動化，以及我們讀的日期](../questions.md#is-this-allowed-by-the-vendors)

## 需要什麼

- 有 systemd 的 Linux、Git、Python 3.11 以上，以及 [Bubblewrap](https://github.com/containers/bubblewrap)。不需要用 `pip` 裝任何東西。較新的 Ubuntu 預設會擋住 Bubblewrap，要先放行：見[疑難排解](../troubleshooting.md)。在 macOS（12.3 以上）上只需要 Git 和 Python，不需要 systemd 和 Bubblewrap，但請先讀 [macOS 沙盒](../macos.md)（英文）。
- 已經登入的 Claude Code，而且 `claude` 要在 `~/.local/bin` 或系統資料夾裡。背景服務看不到只有你的 shell 才找得到的工具，例如用 `nvm` 裝的。
- 一個 Git 專案，而且一行指令就能跑完測試。**用 `unittest` 的 Python 專案最合適。** 其他語言 Avalon 只看得到結束代碼，也還沒有任何一種從頭到尾試過。

WSL2 沒有測過。在 macOS 上，只有 Claude 能寫程式，而且在[沙盒](../macos.md)裡寫；你的測試則沒有沙盒。這個沙盒的自我檢查在 GitHub 的 macOS 15 和 26 機器上，試過的都擋住了，但還沒有真正的 Claude 工作在 Mac 的沙盒裡跑過。新安裝的環境裡，Codex 還不能接卡，Gemini 和 Grok 沒有測過。執行 `avalon open`，就能在同一台機器的瀏覽器打開任務板。
`heavy` 卡（由模型拆成幾張子卡）用在你自己的專案還很新，請先從 `dev` 開始。部分訊息仍是繁體中文，有些時間以 UTC+8 顯示。

## 真的撐得住嗎

目前只有一台主機的數字，就是維護者自己的那台，用的是幾家廠商的付費模型。2026 年 12 月 4 日到 24 日，它 merge 了 443 張卡，除了一張以外，改的都是 Avalon 自己。

| | |
|---|---|
| 從頭到尾沒有擱置過就 merge | 443 張裡的 303 張 |
| 至少被審查退回一次 | 198 |
| 因為刪了測試被退回 | 19 |
| merge 之後又撤銷 | 15 |
| 由維護者或代他操作的 agent 手動續跑的次數 | 至少 139 |

也就是說，大約每三張卡就有一張至少擱置過一次，它並不是完全不用人管。這是一份程式碼、一個人操作的結果，還沒有其他人的數字。

## 什麼時候該用別的

- 你想邊看邊指揮 agent 做事：直接用你的 AI 寫程式工具，或用 [Claude Squad](https://github.com/smtg-ai/claude-squad) 這類對話管理工具；
- 你想在 Kubernetes 上跑 agent，由它們開 pull request：[Optio](https://github.com/jonwiggins/optio) 就是為此而做；
- 你的專案沒有信得過的測試，或程式碼不能送給 AI 廠商；
- 你需要隔離惡意程式碼。Avalon 不是安全邊界。

## 接著讀

| 我想… | |
|---|---|
| 問難一點的問題 | [問與答](../questions.md) |
| 看它怎麼組成，附檔名 | [運作方式](../how-it-works.md) |
| 知道 agent 在我的機器上讀得到什麼 | [安全模型](../security-model.md) |
| 用在自己的專案 | [你的專案](../your-project.md) |
| 用範例資料看看任務板 | [示範模式](../demo-mode.md) |
| 解決問題 | [疑難排解](../troubleshooting.md) |

## 關於這個專案

要做什麼由一位維護者決定，程式由 AI agent 透過 Avalon 自己寫出來。目前還不收程式碼貢獻，但歡迎[回報問題和提供想法](../../CONTRIBUTING.md)。
第一個可以正式使用的版本預計在 2027 年 1 月推出。想收到通知，請在 GitHub 這個專案頁面上方選 **Watch → Custom → Releases**。

用程式操作各家 AI 工具時，請遵守該廠商的條款。Avalon 和這些廠商都沒有關係。

[Apache License 2.0](../../LICENSE)
