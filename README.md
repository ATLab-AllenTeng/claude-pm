<div align="center">

# 📥 收件匣

### 讓你的 agent 別再停在那邊等你回一句「好」

Claude Code 專用的「決定信箱」：agent 要你拍板的事、做完要你知道的結果，統一放進一個網頁。<br>
你有空時一次看完、一次回答，**答案自動回到 agent 手上**。

![license MIT](https://img.shields.io/badge/license-MIT-green) ![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue) ![Claude Code plugin](https://img.shields.io/badge/Claude_Code-plugin-d97757) ![macOS | Linux | Windows](https://img.shields.io/badge/macOS_%7C_Linux_%7C_Windows-supported-6c757d) [![測試](https://github.com/ATLab-AllenTeng/claude-pm/actions/workflows/test.yml/badge.svg)](https://github.com/ATLab-AllenTeng/claude-pm/actions/workflows/test.yml)

<img src="docs/demo.gif" alt="示範：在收件匣網頁選答案、寫補充、送出，agent 立刻收到" width="760">

</div>

---

## 你是不是也遇過這些事？

- 讓 agent 跑起來就去吃飯，回來發現它 20 分鐘前就停在「要用 A 還是 B？」
- 同時開了三個對話，每一個都在問你問題，你得一個一個切過去回
- 答案打在對話裡，換個對話它就不知道，隔天又得再解釋一次

**收件匣把「問你」這件事從對話裡拿出來。** agent 繼續做不需要你的部分，要你決定的事排隊放好，你方便的時候再處理。

<div align="center">
<img src="docs/flow.png" alt="流程：agent 出題，你在網頁回答，答案自動回到 agent" width="900">
</div>

## 長這樣

<div align="center">
<img src="docs/shot-answering.png" alt="收件匣網頁：題目、選項、推薦標記與補充欄" width="760">
</div>

每一題都附上**來源**（哪個專案問的）、**期限**、**推薦選項**和一個補充欄。選好、寫幾句，按「送出全部已答」就好。

<table>
<tr>
<td width="62%" valign="top">
<img src="docs/shot-received.png" alt="送出後，每題顯示「agent 已收到」">
<p align="center"><sub>送出後看得到每題有沒有被 agent 收走</sub></p>
</td>
<td width="38%" valign="top">
<img src="docs/shot-mobile.png" alt="手機版畫面">
<p align="center"><sub>手機版（寬度 390 的實際畫面）</sub></p>
</td>
</tr>
</table>

<div align="center">
<img src="docs/shot-reports.png" alt="收件匣網頁：上方是分頁列，目前在「完成摘要」頁，每則有意見欄與「已讀，刪除」" width="760">
</div>

網頁分成五頁：**待你回答**、**回覆你的問題**、**完成摘要**、已回答、已收起。分頁上有數字，前三頁有東西時數字會標亮。「已收起」只在點開時才載入，列最近 100 題。

- **完成摘要**：agent 做完一件事放一則，寫做了什麼、結果在哪、驗證到哪。同一個主題更新好幾次時收成一張卡，只顯示最新一則，先前的點開就看得到。
- **回覆你的問題**：你在對話裡問 agent 的問題，它除了在對話裡回答，也放一份在這裡，不會被其他代理的訊息洗掉。

這兩種讀完按「已讀，刪除」就不見了；有意見或想追問，寫一句再刪，會送回給 agent。

## 為什麼好用

| | |
|---|---|
| **題目集中** | 所有對話的問題在同一個網頁，來源、期限、推薦選項一眼看完，不用切視窗 |
| **一次回完** | 逐題先送，或一次「送出全部已答」。草稿會自動保存，重新整理也不會掉 |
| **答案自動回去** | 用 Claude Code 的 hook：你送出後，agent 下一輪開始時答案就已經在它的上下文裡，不用你再貼 |
| **不叫 AI、不上雲** | 只用 Python 標準庫。題目就是 agent 寫的那一份，資料全部放在你自己的電腦 |
| **預設安全** | 只開在本機，所有操作都要 token；題目文字一律當純文字顯示，不會被執行 |
| **手機、遠端也能回** | 搭配 Tailscale Serve 或 Cloudflare Tunnel，手機或別台電腦用 HTTPS 就能開，服務本身不對外（見下方進階說明） |
| **三個平台都能跑** | macOS、Linux、原生 Windows（不需要 WSL），每次改動都在三個平台上跑測試 |
| **問了有紀錄** | 你在對話裡問 agent 的問題，回答也會放一份進收件匣的「回覆你的問題」頁，不怕被洗掉；想追問寫一句就會送回去 |
| **做完有摘要** | agent 做完一件事可以放一則「完成摘要」，在收件匣裡自成一區。你讀完按刪除就不見了，有意見寫一句就會送回給它 |

## 30 秒開始

在 Claude Code 裡輸入：

```
/plugin marketplace add ATLab-AllenTeng/claude-pm
/plugin install inbox@claude-pm
```

> 這是 [chenjackle45/claude-inbox](https://github.com/chenjackle45/claude-inbox) 的分支版本，marketplace 名稱是 `claude-pm`，可以和原版同時安裝。和原版的差別見「[這個分支多了什麼](#這個分支多了什麼)」。

裝好後重開一次 Claude Code，然後對 agent 說：

> 有要我決定的事，就放進收件匣。

就這樣。agent 會自己用 `inbox ask` 出題，並印出網頁網址。想長期生效，把上面那句寫進專案的 `CLAUDE.md`。

**你送出之後，agent 看到的是這樣：**

```
收件匣：使用者回覆了 2 則。

【q-20261107-144835-480d】登入頁要不要保留帳密登入？
使用者選：A 保留帳密登入，兩種並存
補充：先留著，下個月再看有沒有人還在用。

照回覆繼續做；這件處理完可跑 inbox close <題號> 把它收起來。
```

想自己出一題、放一則摘要試試看：

```bash
inbox ask --title "要不要上新版？" --option "A=上" --option "B=不上" --recommend A
inbox report --title "新版：完成，已上線" --body "測試都過。"
inbox reply --title "收件匣重開機會不見嗎？" --body "不會，資料存在磁碟上。"
```

> `inbox` 指令是給 agent 的 Bash 用的。你自己在終端機試的話，改用 `python3 <plugin 資料夾>/inbox/inbox.py`（Windows 用 `python`），後面的參數一樣。

## 你已經有自己的開發規則？疊上去，不要換掉

收件匣不會動你的 `CLAUDE.md`、`AGENTS.md` 或任何現有流程。它只加三樣東西：一個 `inbox` 指令、一個網頁，和幾個 hook（每輪開始時把答案送進 agent、對話停下後有新回覆就叫醒它、對話結束時記一筆）。

所以你原本的規則照舊：哪些事要先問你、哪些事 agent 可以自己決定，都沒有改變，只是「問你」的地方從對話換成收件匣。想讓 agent 這樣用，把下面這段貼進你的 `CLAUDE.md`：

```markdown
## 收件匣
需要問我的事（照上面的規則本來就要問我的那些），一律用 `inbox ask` 放進收件匣，不要在對話裡停下來等。
不需要問我的事，照原本的規則自己決定，不要因為有收件匣就多問。
一件事做完，用 `inbox report` 放一則完成摘要：做了什麼、結果在哪、驗證到哪。
我在對話裡問你問題時，除了在對話裡回答，也用 `inbox reply` 放一份完整的回答進收件匣。
我在對話裡補充或更正收件匣裡還在的東西時，用 `inbox edit <題號>` 改原本那一則，不要另外放新的。
```

沒有自己的規則也沒關係，直接用預設就行。

## 🎁 附贈：總PM 模式

一個常駐的對話帶好幾條工作線、自己不寫程式，只負責派工、裁決、追進度，而你**只看收件匣**。輸入 `/inbox:pm` 就能看到完整的操作說明，包含狀態檔怎麼寫、什麼事該出題給你、哪些事一定要先問你。

這是給還沒有自己流程的人用的預設做法。你已經有自己的總PM、狀態檔或審查流程時，agent 會沿用你的，只補收件匣那一塊，不會另建一套。

**依工作難度選模型。** 總PM 不會讓每條線都沿用它自己的模型：照步驟做的事用最快最便宜的，一般的開發與分析用中階，要自己做設計判斷或做錯代價很高的才用最強的。審查者不會比被審的線低；做壞了就升一級重派。你指定了就照你的。

**做完會自己收尾。** 一條線結束後，總PM 會停掉它還在跑的子代理或背景指令、拆掉它的 worktree、刪掉已合併的本機分支，避免沒關的對話一直佔記憶體、worktree 一直佔磁碟。放棄或擱置的分支會留著；有沒存下的修改、或它不知道來歷的東西，會先問你。

**你問的問題，回答也進收件匣。** 你在對話裡問總PM 問題時，它照常在對話裡回答，同時用 `inbox reply` 放一份完整的回答到「回覆你的問題」頁。它同時在跑好幾條線，對話裡的訊息很快就被洗掉，這樣你晚點看也找得到。

**每條線做完會給你一則摘要。** 一條線有了結果（合進 main、放棄、擱置），總PM 會用 `inbox report` 放一則完成摘要：做了什麼、結果在哪、驗證到哪、它自己代決了什麼。摘要和要你決定的題目分開顯示，讀完就刪，不用等 agent 收，也不會留著佔空間。

**遠端操作時也能派工。** 用 Remote Control 從手機或別台電腦操作總PM 時，它開不了獨立的 worker 對話（那個功能只接受在桌面 app 本機發起）。這時它會改用子代理當工作線，各自在自己的 worktree 裡做，你在遠端看得到它們的進度。差別是子代理活在總PM 的對話裡，你不能直接跟某一條線講話，要調整得透過總PM。

## 不用 Claude Code 也能用（Codex 等其他 agent）

收件匣的核心是一支 Python 指令加一個網頁，不綁 Claude Code。plugin 只是 Claude Code 專用的打包。其他 agent 能在 shell 裡直接跑同一支指令：

```bash
git clone https://github.com/ATLab-AllenTeng/claude-pm
python3 claude-pm/inbox/inbox.py ask --title "要不要上新版？" --option "A=上" --option "B=不上"
python3 claude-pm/inbox/inbox.py wait --timeout 1800   # 有回覆時印出答案並結束
```

其他 agent 沒有 Claude Code 的 hook，答案不會自動出現在上下文，要靠它自己跑 `wait` 或 `take` 去拿。把下面這段貼進它的規則檔（例如 `AGENTS.md`），路徑換成你放的位置：

```markdown
## 收件匣
需要問我的事，用下面的指令放進收件匣，不要在對話裡停下來等：
python3 /path/to/claude-pm/inbox/inbox.py ask --title "..." --option "A=..." --option "B=..."
先做不受這題影響的工作。一定要等答案時，在背景跑 `... inbox.py wait --timeout 1800`。
處理完一題後跑 `... inbox.py close <題號>`。
```

兩個限制：
- 程式靠環境變數 `CLAUDE_CODE_SESSION_ID` 認出題的對話。其他 agent 沒有它，題目會變成匿名，同一個專案資料夾裡的任何 agent 都拿得到答案。兩個 agent 同時在同一個專案出題時，可能拿到對方的答案。
- 這個用法還沒有拿 Codex 等實際跑過，是依程式行為寫的。

## 這個分支多了什麼

原版是 [chenjackle45/claude-inbox](https://github.com/chenjackle45/claude-inbox)。這個分支在它上面加了這些：

| | |
|---|---|
| **原生 Windows** | 不需要 WSL。檔案鎖、編碼、背景服務、指令入口都改成跨平台 |
| **完成摘要** | `inbox report`：做完的結果自成一區，讀完即刪，有意見會送回 agent |
| **回覆你的問題** | `inbox reply`：你在對話裡問的問題，回答也放一份進收件匣，讀完即刪，追問會送回 agent |
| **分頁** | 網頁分成待你回答、回覆你的問題、完成摘要、已回答、已收起五頁，分頁上有數字 |
| **慢網路也能用** | 輪詢只傳待處理的題目，內容沒變只回 304，回應用 gzip 壓縮；網路慢時自動拉長間隔，網頁在背景時暫停 |
| **遠端也能看** | `public_url` 設定搭配 Tailscale Serve 或 Cloudflare Tunnel，用 HTTPS 從手機或別台電腦開；可以同時設好幾個網址 |
| **LINE 通知** | 有東西 30 分鐘沒回應時推一則 LINE，只有數量和網址，不帶題目內容；勿擾時段累積到早上才發 |
| **答案不會送丟** | 成功交給 agent 才標成已送達；用 `SessionEnd` 判斷對話結束，閒置的對話不會被別的對話搶走答案 |
| **總PM 遠端也能派工** | 開不了獨立對話時改用子代理；每條線結束發一則完成摘要 |
| **自己收拾** | 收起超過 30 天的題目自動清掉；背景服務閒置 12 小時自己結束；`inbox stop` 不會誤殺別的程式 |
| **多幾層防護** | 頁面加 CSP、已回答的題目不收第二則、格式不對的請求回錯誤碼、走沒加密的網路時印出提醒 |
| **自動化** | 三個平台的 CI；合進 `main` 自動推進版號，已安裝的人拿得到更新 |

覺得有用的話，請到[原版](https://github.com/chenjackle45/claude-inbox)按個 ⭐ **Star**，功勞是原作者的。

---

<details>
<summary><b>進階：指令與設定一覽、從手機看、LINE 通知、資料放哪、答案送給哪個對話、原生 Windows</b></summary>

### 指令一覽

| 指令 | 做什麼 |
|---|---|
| `inbox ask --title ... [--option A=...] [--recommend A] [--body ...] [--deadline ...]` | 出一題。加 `--info` 是知會，使用者按「我知道了」就好 |
| `inbox report --title ... [--topic ...] [--body ...]` | 放一則完成摘要，使用者讀完就刪。同一個 `--topic` 的收成一張卡；沒給就用標題「：」前面那段當主題 |
| `inbox reply --title ... [--body ...]` | 把對使用者提問的回答放一份進收件匣，使用者讀完就刪 |
| `inbox wait [--timeout 秒]` | 等到有新回覆才結束（預設等 1800 秒） |
| `inbox take` | 馬上取出這個對話的新回覆 |
| `inbox watch [--max-seconds 秒]` | 給 `Stop` hook 用：在背景等這個對話的新回覆，有就以 exit code 2 叫醒它 |
| `inbox edit <題號> [--title ...] [--body ...] [--option ...]` | 就地修改還沒回答、還沒讀完的一則，沒給的欄位不動。網頁標「已更新」，你寫到一半的字會留著，不會再發 LINE |
| `inbox show <題號>` | 印出一則目前的完整內容 |
| `inbox recent [--count N] [--all]` | 最近已經交給 agent 的回覆原文（留 200 則）。懷疑回覆沒收到時查 |
| `inbox close <題號>...` | 把處理完的題目收起來 |
| `inbox list [--all]` | 列出題目與摘要 |
| `inbox url` | 印出帶 token 的網址 |
| `inbox start` / `inbox stop` | 啟動、停止背景服務 |
| `inbox prune [--days N]` | 馬上清掉收起很久的題目 |
| `inbox line-test` | 發一則測試訊息到 LINE，確認通知設定。見「LINE 通知」 |
| `inbox autostart on [--at-startup]` / `off` / `status` | Windows：用工作排程器在登入時（或開機時）自動啟動服務。見「原生 Windows」 |

`--body` 太長時改用 `--body-file 檔案`；`--from 名稱` 可以改顯示的來源（預設是專案資料夾名）。

### 設定一覽

`~/.claude-inbox/config.json`，全部都可以不寫。改完要 `inbox stop` 再 `inbox start` 才生效。

| 設定 | 預設 | 意思 |
|---|---|---|
| `host` | `127.0.0.1` | 服務聽在哪個位址。只支援 IPv4 |
| `port` | `7799` | 服務的埠 |
| `token` | 自動產生 | 開網頁和呼叫 API 都要帶。想換就刪掉這一行，下次會重新產生 |
| `public_url` | 沒有 | 你在別台裝置上實際打開的網址（例如 Tailscale Serve 給的）。好幾個就寫成清單，排第一個的是 agent 出題時給你的網址。見「從手機或別台電腦看」 |
| `idle_hours` | `12` | 沒有待回答的題目與未讀摘要、又這麼久沒人連進來，服務自己結束。`0` 是不自動結束 |
| `takeover_hours` | `24` | 出題的對話沒正常結束、又這麼久沒動靜，同專案的其他對話才接手它的答案。`0` 是只認結束通知 |
| `keep_days` | `30` | 收起的題目留幾天。`0` 是不自動清 |
| `line_notify` | 關閉 | 有東西 30 分鐘沒回應時推 LINE 通知。見「LINE 通知」 |

### 從手機或別台電腦看

預設只開在本機。人不在那台機器前面時（遠端操作、用手機），有三種做法。裝了 Tailscale 的裝置用 Tailscale Serve，沒裝的電腦用 Cloudflare Tunnel，這兩個可以同時開；第三種是讓服務直接聽網路位址。

#### 建議：Tailscale Serve

服務照樣只聽本機，由 [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve) 提供 HTTPS 並轉進來。只有你 tailnet 裡的裝置連得到，不會公開到網際網路；本機的 `localhost` 也照常能用。

1. 跑收件匣的機器和你的手機都裝 Tailscale，登入同一個帳號。
2. 在跑收件匣的機器上開代理（`7799` 換成你 `config.json` 裡的 `port`）：

   ```bash
   tailscale serve --bg 7799
   ```

   它會印出一個 `https://機器名.tailnet名.ts.net` 的網址。
3. 把那個網址寫進 `~/.claude-inbox/config.json`：

   ```json
   { "port": 7799, "public_url": "https://機器名.tailnet名.ts.net" }
   ```

4. 重新啟動服務，拿帶 token 的網址：

   ```bash
   inbox stop
   inbox start
   ```

   會印出「外部」和「本機」兩個網址，手機開「外部」那個。之後 agent 出題時給的也是這個網址。

要知道的事：

- **不要用 `tailscale funnel`**。Funnel 會把服務公開到網際網路，那時 token 是唯一的防線。
- **代理會一直開著**，重開機後也在，和收件匣服務有沒有在跑無關。不用時跑 `tailscale serve --https=443 off`。
- **收件匣服務閒置會自己結束**（見下方 `idle_hours`），那時「外部」網址會顯示錯誤頁，到 agent 下次出題才恢復。想讓它一直開著就設 `"idle_hours": 0`。
- **443 已經被你別的 Serve 佔用**時，改用別的埠：`tailscale serve --bg --https=8443 7799`，`public_url` 也要帶上 `:8443`。不能用子路徑（`--set-path`），收件匣的網頁只能放在網址的根。
- `public_url` 只收「協定＋主機＋埠」，不要帶路徑。寫錯時 `inbox url` 會提醒並忽略它。

#### 沒裝 Tailscale 的電腦：Cloudflare Tunnel + Access

想從不能裝 Tailscale 的電腦（例如公司電腦）打開時用這個。[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/setup/secure-private-apps/private-web-app) 從你的機器主動連出去，不用開防火牆的埠；Cloudflare Access 擋在前面，先用 email 一次性驗證碼確認是你，才放行到收件匣。之後仍然要 token，等於兩道門。

需要：一個 Cloudflare 帳號、一個 DNS 託管在 Cloudflare 的網域，再開通 Zero Trust 選免費方案（50 人以下免費；開通時仍要填付款資料，但不會收費）。

1. 到 Cloudflare One 後台，選 **Get Started** → 「Set up secure access to private apps from any browser」的 **Get started** → 「Connect a private web application」的 **Continue**。
2. 應用程式填：主機 `localhost`、協定 `HTTP`、埠 `7799`（換成你 `config.json` 裡的 `port`）。
3. 選網域、填子網域，例如 `inbox.你的網域`。
4. 存取政策**只填你自己的 email**。登入時 Cloudflare 會寄驗證碼到這個信箱。登入頁沒有「寄驗證碼」的選項時，到 **Integrations** → **Identity providers** 加一個 **One-time PIN**：新建的組織預設只有「用 Cloudflare 帳號登入」。
5. 建一條 tunnel，作業系統選 Windows，用**系統管理員身分**開命令提示字元，貼上後台給的指令。它會把 `cloudflared` 裝成服務，重開機後自己起來。
6. 把新網址加進 `~/.claude-inbox/config.json` 的 `public_url`，寫成清單。到哪都打得開的放第一個，agent 出題時給的就是它：

   ```json
   { "port": 7799, "public_url": ["https://inbox.你的網域", "https://機器名.tailnet名.ts.net"] }
   ```

7. `inbox stop` 再 `inbox start`，會印出每個外部網址。

要知道的事：

- **Access 是這條路的重點**。網址在網際網路上誰都連得到，擋人的是 Access 的登入；拿掉 Access，就只剩 token 一道防線。不要改用不需要帳號的 `trycloudflare.com` 臨時網址，它沒有 Access。
- **Cloudflare 看得到內容**。HTTPS 在 Cloudflare 那裡解開，再經 tunnel 送進來。Tailscale Serve 沒有這個中間人。
- **登入會過期**。過期後網頁會提示重新整理、重新登入；沒送出的答案留在瀏覽器裡，不會不見。
- **收件匣服務閒置結束時**，外部網址會顯示 Cloudflare 的錯誤頁，到 agent 下次出題才恢復。
- **不用時**到 Cloudflare 後台刪掉那條 tunnel，或在機器上用系統管理員身分跑 `cloudflared service uninstall`，再把網址從 `public_url` 拿掉。

#### 加到 iPhone／iPad 主畫面

在 Safari 打開收件匣後，用「分享 → 加入主畫面」就能把它變成一個 App 圖示。

第一次從圖示打開時，會出現「貼上收件匣網址」的畫面。這是因為打開網頁時，token 會從網址列移掉（不留在瀏覽紀錄和截圖裡），加到主畫面時存下的網址就沒有 token；而且主畫面 App 的資料跟 Safari 分開存。把 `inbox url` 印出的完整網址貼上一次，勾著「記在這台裝置」，之後打開就不用再貼。換過 token 時，畫面會再請你貼一次新網址。

在一般瀏覽器裡，「記在這台裝置」預設不勾，token 只留在那個分頁。公用電腦不要勾。

#### 另一種：直接綁到網路位址

不想用 Serve 的話，可以讓服務直接聽某個位址：

```json
{ "host": "你的 Tailscale 或內網位址", "port": 7799 }
```

這樣走的是沒加密的 HTTP，而且本機要改用那個位址開，`localhost` 會連不上。

> **內網位址要小心。** 收件匣走的是沒加密的 HTTP，token 就在網址裡。Tailscale 的連線本身有加密，可以放心用；一般內網或 Wi-Fi 上，同一個網路的人看得到 token，拿到就能用你的名義回答，等於直接對 agent 下指令。位址不是本機也不是 Tailscale 時，`inbox ask`、`inbox start`、`inbox url` 會印出提醒。

位址只支援 IPv4。token 不分本機或遠端，第一次使用時自動產生，寫進同一個檔（macOS／Linux 上檔案權限 600，資料夾權限 700）。改位址或換 token 後都要重新啟動服務：`inbox stop` 再 `inbox start`。執行中的服務不會自動套用新設定，舊 token 在它重啟前仍然有效。用 `inbox url` 可以印出帶 token 的完整網址。

服務不會一直掛著：沒有等你回答的題目、而且 12 小時沒人連進來，它會自己結束，下次 agent 出題時自動再啟動。要改時間，在 `config.json` 加 `"idle_hours": 小時數`；設 `0` 就不自動結束。

### LINE 通知

有新的題目、知會題、回覆或完成摘要，而且最新一則放進來後 30 分鐘都沒有回應（沒作答、沒收起、沒刪掉），服務就推一則 LINE 給你。期間每進來一則就從它重新計 30 分鐘，發的時候把這段時間累積的一起算進去。只開網頁不算回應。

通知只有各分頁的數量和網址，例如：

```
收件匣：待回答 2 題、完成摘要 1 則（最早一則 10:32 放入，已超過 30 分鐘）
https://機器名.tailnet名.ts.net/?openExternalBrowser=1
```

題目標題、內容和 token 都不會出現在 LINE。網址後面的 `openExternalBrowser=1` 讓 LINE 用手機的預設瀏覽器開，那裡才記得住 token；第一次開要貼一次 `inbox url` 印出的完整網址，勾「記在這台裝置」。

其他規則：

- **每則只通知一次。** 通知過的項目之後不再提醒，記在 `notify-state.json`。
- **勿擾時段** 預設 23:00 到 07:00（照這台機器的時間）。時段內到期的先累積，07:00 發一則。
- **免費額度** LINE 官方帳號免費方案每月 200 則。用完後 LINE 會拒送，服務在 `server.log` 記一筆，當月不再推，下個月 1 日自動恢復；網頁收件匣不受影響。
- **出錯時** 網路斷了，下一輪（30 秒後）用同一個 retry key 再送，不會重複；token 或 user_id 不對時記一筆並暫停，改好 `line.json` 後自動再試。

#### 設定步驟

1. 在 [LINE Developers Console](https://developers.line.biz/console/) 建一個 Messaging API channel（會同時建一個 LINE 官方帳號），用手機的 LINE 把這個官方帳號加為好友。
2. 在 channel 的 **Basic settings** 分頁找到 **Your user ID**（`U` 開頭），在 **Messaging API** 分頁最下面發一個 **Channel access token (long-lived)**。
3. 在跑收件匣的機器上建 `~/.claude-inbox/line.json`（Windows 是 `%USERPROFILE%\.claude-inbox\line.json`）：

   ```json
   { "channel_access_token": "剛發的長期 token", "user_id": "U 開頭的那串" }
   ```

   token 只放這個檔，不要放進 `config.json`、不要進 git。把檔案權限限縮到自己：

   ```powershell
   # Windows（PowerShell）
   icacls "$HOME\.claude-inbox\line.json" /inheritance:r /grant:r "${env:USERNAME}:F"
   ```

   ```sh
   # macOS／Linux
   chmod 600 ~/.claude-inbox/line.json
   ```

4. 在 `~/.claude-inbox/config.json` 加一段 `line_notify`（`url` 填 Tailscale Serve 的網址，不要填會擋登入的網址，也不要帶 token）：

   ```json
   {
     "line_notify": {
       "enabled": true,
       "url": "https://機器名.tailnet名.ts.net"
     }
   }
   ```

5. 跑 `inbox line-test`，手機收到測試訊息就表示 token 和 user_id 都對了。
6. `inbox stop` 再 `inbox start`，讓服務帶著新設定重開。

`line_notify` 可以設的欄位：

| 欄位 | 預設 | 意思 |
|---|---|---|
| `enabled` | `false` | `true` 才會發。沒有 `line.json` 時就算開了也不動作 |
| `url` | 沒有 | 通知裡放的網址，只收「協定＋主機＋埠」。沒設就不放連結 |
| `wait_minutes` | `30` | 最新一則放進來後幾分鐘沒回應才發 |
| `quiet_hours` | `["23:00", "07:00"]` | 勿擾時段，可以跨午夜。設 `null` 就不設勿擾 |
| `kinds` | `["ask", "info", "reply", "report"]` | 要通知的種類：題目、知會題、回覆、完成摘要 |

LINE 在中國大陸被封鎖，人在那裡時收不到通知。

### 更新

Claude Code 不會自動更新這個 marketplace（除非你在 `/plugin` 的 Marketplaces 裡開啟 auto-update）。要拿新版：

```
/plugin marketplace update claude-pm
/reload-plugins
```

更新 plugin 不會重啟已經在跑的收件匣服務。更新後跑一次 `inbox stop`，下次出題會用新程式自動再啟動。

**Windows 一鍵更新**：把 [`scripts/update-inbox.bat`](scripts/update-inbox.bat) 存到桌面，雙擊執行。它會依序做四件事：更新 marketplace、更新 plugin、找出快取裡最新的版本、用新版 stop 再 start 收件匣服務。最後印出網址，視窗停著讓你看結果。做完後，正在跑的 Claude 對話各執行一次 `/reload-plugins`。

### 資料放哪

`~/.claude-inbox/`（可用環境變數 `CLAUDE_INBOX_HOME` 改）：

| 檔 | 內容 |
|---|---|
| `questions/*.json` | 題目、完成摘要與回覆，一則一檔（摘要是 `r-` 開頭，回覆是 `a-` 開頭） |
| `events.jsonl` | 你的回答、送達紀錄、收起紀錄；平常只增不改，清理舊題目時才會改寫 |
| `config.json` | 位址、埠、token、閒置幾小時自動結束、多久沒動靜讓別的對話接手、收起的題目留幾天、LINE 通知設定 |
| `line.json` | LINE 的 channel access token 與你的 user ID（自己建，見「LINE 通知」） |
| `notify-state.json` | 哪些項目已經用 LINE 通知過、還在重試的那一則、本月額度是否用完 |
| `sessions/` | 每個對話最後一次有動靜的時間、是否已經結束、目前的 watcher、已經為哪些回答叫醒過（檔名是對話代號的雜湊） |
| `watch.log` | `inbox watch` 何時開始、叫醒、結束 |

題目與答案都是明文，不要放密碼或金鑰。

資料會自己清：服務啟動時、以及之後每天一次，會刪掉收起超過 30 天的題目和它們的紀錄。還沒回答、或回答了還沒收起的題目放再久也不會刪。完成摘要和回覆不走這套：你按「已讀，刪除」就立刻刪掉，還沒讀的會一直留著。要改天數，在 `config.json` 加 `"keep_days": 天數`；設 `0` 就不自動清。想馬上清一次可以跑 `inbox prune`（`--days N` 可以臨時指定天數）。

### 答案送給哪個對話

答案送回出題的那個對話，不管它現在在哪個資料夾。那個對話只是閒置、Claude Code 還開著的話，答案放多久都留給它，你回到那個對話送出下一句時就會收到。

對話停下來時，`Stop` hook 會在背景跑 `inbox watch` 等這個對話的新回覆（最多 12 小時）。你一回答，它就以 Claude Code 的 `asyncRewake` 叫醒那個對話，不用等你回去送出下一句。只在那個對話的 Claude Code 還開著時有效；同一則回答只叫醒一次。叫醒的紀錄寫在 `watch.log`。這需要支援 `asyncRewake` 的 Claude Code，不支援的舊版可能把它當成一般 hook 同步執行，讓對話卡在停下的地方直到逾時。已在原生 Windows 上的 Claude Code 2.1.346 實測：本機與 Remote Control 對話都能叫醒，閒置 2.5 小時後回覆也照樣叫醒；叫醒後由 agent 自己跑 `inbox take` 取回答案。

出題的對話結束後（關掉、`/clear`、用 `/resume` 切到別的對話），同一個專案（同一個 git 根目錄）裡的其他對話下一輪就會拿到；同一個對話之後被 resume 回來、答案還沒被拿走的話，還是它自己拿。對話沒正常結束就消失（當機、被強制關掉）時收不到結束通知，改看時間：24 小時沒有任何動靜，同專案的其他對話才接手。要改時間，在 `config.json` 加 `"takeover_hours": 小時數`；設 `0` 就只認結束通知、不靠時間猜。

每則答案成功交給 agent 後就不再送；交到一半被中斷的會在下次重送。

### 安全

- 只收 `Host` 與 `Origin` 符合的請求，擋掉別的網頁偷打你的本機服務。
- 所有 API 都要 token，本機也一樣：答案會被放進 agent 的上下文，不能讓同一台機器上的其他程式隨便寫入。
- 頁面把題目文字當純文字顯示，只有網址會變成連結。
- 回答只在你的機器上流動，沒有任何外送。開了 LINE 通知時，送到 LINE 的只有各分頁的數量和你設的網址，題目、回答與 token 都不送。

### 需求

Python 3.9 以上。答案自動送回 agent 需要 Claude Code；其他 agent 的用法見上方。支援 macOS、Linux、WSL 與原生 Windows，每次推送都會在這三個平台上跑測試。沒有其他依賴。

### 原生 Windows

- **需要 Git for Windows**。Claude Code 在 Windows 上用 Git Bash 跑 hook，收件匣的 hook 與 `inbox` 指令都走 `bin/inbox` 這支 sh 腳本。沒裝 Git Bash 的話 hook 不會執行，答案就不會自動送回 agent（用 GitHub 安裝這個 plugin 本來就需要 git）。
- **需要一個真的能執行的 Python**。`bin/inbox` 依序試 `python3`、`python`、`py -3`。Windows 的 `python3` 常是 Microsoft Store 的捷徑，存在但不能執行，所以腳本會先試跑再決定用哪一個。
- **在 PowerShell 或 cmd 裡**自己下指令時用 `bin\inbox.cmd`。它先試 `python`，不能執行時改用 `py -3`（從 python.org 安裝卻沒勾「加入 PATH」時，只有 `py` 啟動器能用）。
- **預設埠 7799 可能綁不到**。Hyper-V、WSL、Docker 會保留一段埠範圍，落在裡面的埠沒人在用也綁不到，`server.log` 會寫出原因。用 `netsh interface ipv4 show excludedportrange protocol=tcp` 查，再到 `config.json` 換一個 `port`。
- **沒有 600／700 這種檔案權限**。`~/.claude-inbox`（也就是 `C:\Users\你\.claude-inbox`）的保護靠使用者資料夾本身的存取控制。
- **背景服務是沒有視窗的獨立行程**，關掉終端機不會把它一起關掉；用 `inbox stop` 停。啟動時也會盡量脫離啟動它的程式所在的工作群組（job object），避免啟動它的 Claude 對話或 app 一關，服務就被一起結束。
- **`server.log` 每一行都有時間**，服務斷掉時可以對照當時發生了什麼事。用 PowerShell 5 看時要加 `-Encoding UTF8`，不然中文會變亂碼：`Get-Content $HOME\.claude-inbox\server.log -Tail 30 -Encoding UTF8`。

#### 開機或登入時自動啟動

收件匣服務平常是 agent 出題時順手啟動的。VM 重開機、或服務被意外中斷後，要等 agent 下次出題才會回來，這段時間網頁打不開，LINE 也不會提醒。要讓它自己回來：

```powershell
inbox autostart on                # 登入 Windows 時啟動（不需要系統管理員權限）
inbox autostart on --at-startup   # 開機就啟動，不必登入；要用「以系統管理員身分執行」的 PowerShell 設定
inbox autostart status            # 看設定與上次執行結果
inbox autostart off               # 取消
```

- 會在工作排程器建立一個叫「Claude Inbox」的排程，執行 `~/.claude-inbox/autostart.py`。它每次挑 plugin 快取裡最新的版本來跑，**更新 plugin 後不用重新設定**。
- 服務已經在跑時不會再起第二個。
- Azure 這類遠端 VM 重開機後通常沒有人登入，要選 `--at-startup`。
- 想讓服務一直開著、不因閒置結束，記得在 `config.json` 設 `"idle_hours": 0`；否則它還是會在閒置 12 小時後自己結束，直到下次開機或 agent 出題才再啟動。

### 開發

```bash
python3 -m unittest discover tests   # Windows 用 python
```

版號不用自己管：每次有東西合進 `main`，`.github/workflows/bump-version.yml` 會把 `.claude-plugin/plugin.json` 的 patch 版號加一（Claude Code 靠版號判斷要不要更新，版號沒變使用者就拿不到新內容）。要進 minor 或 major 時，在 PR 裡自己改 `version`，那次就不會再自動加。

</details>

## 授權

MIT
