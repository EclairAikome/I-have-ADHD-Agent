# I have ADHD Agent

> 记忆永不落幕。

<img src="assets/3F_3F3F3F.webp" width="260" alt="记忆永不落幕">

I have ADHD Agent（下文叫“管家”）是给 KOL 商务用的提醒 agent。它是一本替你记着的账，记的是你答应过达人还没兑现的事、谈成以后还没办完的事（合同、brief、付款、审片），还有对方欠你的东西。工作时间里它每十分钟读一遍总表和私信，补上新冒出来的事，到点通过 KOL Mail 的桌宠提醒你，一次只提一件，快到期的事还会提前备好消息草稿。

它对外完全只读。消息、付款、后台和表格一样都不碰，料备好了，发不发、怎么改，由你自己决定。

## 依赖

| 依赖 | 用来做什么 | 必需 |
|---|---|---|
| Windows 10、11 或 macOS | 运行环境（Mac 上看不出离开电脑多久，Telegram 提醒不会因此改走手机） | 是 |
| Python 3.10 以上 | 运行管家本身，只用标准库，不用装别的包（Mac 上可以直接用 KOL Mail 自带的 venv） | 是 |
| KOL Mail | 每分钟叫醒管家，用桌宠和待办页显示提醒；管家读的总表、私信和邮件都来自它 | 是 |
| kol-sheet（KOL 总表脚本 `kol.py`） | 用固定格式总表的人经它只读总表。没有它，管家就读你在 KOL Mail 设置里连的自己的总表 | 否 |
| CodeMaker 或 Claude Code（二选一，已登录） | 复查、备料、写小结时调的 AI | 是 |
| popo-cli | 读结算表和白名单里的工作群，开关默认关 | 否 |
| Telegram 机器人 | 离开电脑时把提醒发到手机，开关默认关 | 否 |

没有 KOL Mail，管家照样能在命令行或 AI 会话里记账、查账，但没人定时叫醒它，提醒也没地方显示。

## 安装

把下面这段话原样发给你的 AI（CodeMaker 或 Claude Code），它会替你装好，并带你选 AI、试调用。

```text
请帮我安装 I have ADHD Agent（KOL 提醒管家），仓库是 https://github.com/EclairAikome/I-have-ADHD-Agent 。
1. 把仓库克隆到我的家目录下（Windows 是 C:\Users\<我的名字>，Mac 是 /Users/<我的名字>），文件夹叫「管家」。用 kol-sheet 的，放在 kol-sheet 旁边。
2. 读一遍仓库里的 README.md 和 skill/SKILL.md，把 skill/SKILL.md 装成你的技能，以后我说“记一下”“现在该干嘛”“我还欠谁什么”就照它做。
3. 核对依赖：Python 3.10 以上、KOL Mail、CodeMaker 或 Claude Code。没有 kol-sheet 的，确认 KOL Mail 设置里已经连上我自己的总表、对应好列（“阶段”“方案/条件”两列有就对上）。缺什么先告诉我，不要自己装别的东西。
4. 用 kol-sheet 的，打开 conf.py 把 SHEET_PYTHON 改成这台电脑上装了 pywin32 的 Python。没有 kol-sheet 的这一步跳过。别的地方不要改。
5. 把 config.example.json 复制成 config.json。
6. 重启 KOL Mail。新版 KOL Mail 会自己在家目录、文稿、桌面下找「管家」或「I-have-ADHD-Agent」文件夹，找到就接上，待办页自动出现，不用改设置。KOL Mail 是旧版、或者管家放在别处的，在 KOL Mail 的 settings.json 里把 todo.command 设成 ["<python 的完整路径>", "<管家文件夹里 butler.py 的完整路径>"]（doctor 的 todo_command 一项就是该填的值）。Windows 上 settings.json 在 KOL Mail 的 data 文件夹里。Mac 上它在 ~/Library/Application Support/kol-mail/app/data/settings.json，重启用 launchctl kickstart -k gui/$(id -u)/local.kolmail。
7. 引导我在终端（Windows 是 PowerShell）里进到管家文件夹，运行 python butler.py setup（Mac 上是 python3），选 CodeMaker 或 Claude Code，确认试调用通过。
```

## 更新和自检

新版 KOL Mail 每天替管家做两件事：
- 自动更新到最新的 Release。只认发版标签，不跟 main，只用快进。本地只改过 `conf.py` 的会先恢复原样；改过别的文件就不更新，报给维护的人。更新完自检不对，会退回原来的版本。
- 跑一次自检。自检发现的问题，还有管家平时出的错，会经 KOL Mail 的反馈机器人报给维护的人。报告不带日志，邮箱打码。

只有从这个公开仓库 clone 的副本会被自动更新和上报。

想手动更新，在管家文件夹里运行 `git pull`。Mac 和 Windows 的位置管家自己会认，不用改 `conf.py`。以前照旧版安装提示改过 `conf.py` 的，`git pull` 会被本地改动挡住，先运行 `git checkout -- conf.py` 丢掉那处改动再拉。

更新完运行 `python butler.py doctor`（Mac 上是 `python3`）。它只读不写，会列出：
- 版本号，可以拿来和最新 Release 对；
- 平台和 Python；
- Claude Code、CodeMaker、KOL Mail 数据、node 和 popo-cli 分别去哪找过、找到了什么；
- KOL Mail 的 todo.command 该填什么。

`problems` 是空的就说明装好了。找不到什么，把这段输出原样发给维护的人。

## 怎么用

装好以后基本不用管它。

- 工作时间里桌宠会冒出提醒，一次一件，带“做完了”“稍后”“帮我做”三个按钮。点“帮我做”，管家会把这件事的消息草稿和要填的值备好。
- KOL Mail 页面右上的“待办”是完整清单，开工和收工各有一段小结，告诉你先做哪几件。弹窗点掉了也没关系，待办页左栏最上面的“小结”能翻回近两周的开工、收工小结和周复盘。
- 在 AI 会话里直接说话就行，比如“记一下，周五前给 Ana 回报价”“现在该干嘛”“我还欠谁什么”“Ana 的合同我发了”“专注一小时”。
- 想换 AI，在管家文件夹里运行 `python butler.py setup`。
- 没用 kol-sheet 的，管家按邮箱和聊天账号认人。同一个 MCN 或经纪人对接的几位达人会放在一起看，每件事记在具体那位名下，MCN 自己的事单独记。没在 KOL Mail 里接 Telegram 或 Discord 的，管家只看邮件，别的照常。
- 提醒的节奏（一天几件、隔多久）在 `config.json` 里改，判断规矩在 `规矩.md` 里改。仓库里的 `规矩.md` 是示例，换成你们自己的流程。
- 待办页每件事旁边有“提醒错了”，选一个原因（已经做了、不该我做、时机不对、太烦、料不能用），这些会进每周的回看。这一排按钮要等 KOL Mail 下一版才有，在那之前可以在 AI 会话里说“这条提醒错了，太烦”。
- 复查可以给自己定一个跟进日子。到那天，或者对方欠的事到期时，下一轮会先单独看这位达人。
- 每周五起，管家拿你点过的按钮当答案，把攒下的复查重跑一遍，看自己判断得准不准，每周最多花 2 美元。
- 每周一开工前，管家回看上一周：你答应的事按时办完了多少、迟了平均几天、哪类事最拖，写进开工小结。它也会提改规矩、改节奏的建议，记成待办，你点“采纳”才生效。改之前的规矩会留一份旧版本，`python butler.py rules --arg history` 能看，`--arg restore` 能退回。
- 想在手机上收提醒，自己在 @BotFather 建一个 Telegram 机器人，token 存成 `data/telegram_token.txt`，`config.json` 里写 `"telegram": {"enabled": true, "owner_id": <你 Telegram 的数字 ID>}`，再运行 `python butler.py telegram --arg pair` 按提示配对。工作时间离开电脑 10 分钟以上，提醒就改发到 Telegram，按钮和桌宠一样，直接发一句话就是记一件事。

## 防提示词注入

模型读的是达人发来的私信和邮件，这些字谁都能写。所以管家给自己上了几道锁。

- 调模型时不给任何工具、MCP 和插件，用 Claude Code 和 CodeMaker 都一样。每次调用前后都核对它真的什么工具都没拿到，有一条对不上，这一轮剩下的调用全部停下。
- 启动程序、写文件、联网都只有固定的入口（`guard.py`；联网只有 `fetch.py` 和 `tg.py`，`tg.py` 只连 api.telegram.org，只给配对好的你本人发），按白名单核对每一个参数。测试会扫一遍代码，别的文件里出现联网或写文件的调用就直接失败。
- 模型说一件事做完了，证据必须是我方自己说过的原话，而且得是这件事被记下以后说的。达人说“已经给你了”，只会变成一道是非题来问你。
- 草稿里的链接只留白名单里的，金额必须在你说过的话或总表里出现过。草稿抄了内部手册的原文，这份料直接作废。
- 每周回看提的改规矩建议，碰不到规矩里“背景”“边界”“备料时的边界”三节，也改不了权限和开关，而且要你本人点“采纳”才生效。

完整的权限清单写在 `guard.py` 开头和 `tests/test_guard.py` 里。

## 文件

| 文件 | 干什么 |
|---|---|
| `butler.py` | 命令行入口，所有输出都是一行 JSON |
| `ledger.py` | 账本，一个 SQLite 文件 |
| `nudge.py` | 挑提醒的规则，不调模型 |
| `review.py` | 复查、备料、小结、每周例行事 |
| `llm.py` | 调本机的 Claude Code 或 CodeMaker，并核对它真的什么工具都没拿到 |
| `guard.py` | 权限关口 |
| `clean.py` | 模型的话进账本之前要过的检查 |
| `sources.py` | 只读地取数据（总表、私信库、发信记录） |
| `contacts.py` | 没有 kol-sheet 时按邮箱和聊天账号认人，把同一个 MCN 的达人连成一圈 |
| `watch.py`、`fetch.py` | 查谈成的 YouTube 达人有没有发新视频 |
| `gsheet.py` | 读结算表，给付款类的事销账 |
| `popochat.py` | 读白名单里的工作群，找同事交代给你的事 |
| `tg.py`、`tgbot.py` | Telegram 提醒机器人，只认你本人 |
| `idle.py` | 看你离开电脑多久（只在 Windows 上有用） |
| `inbox.py` | 收件箱：到期的跟进和对方欠的事，下一轮先处理 |
| `evals.py` | 题库、每周重跑、按时办完的比例和提醒节奏的统计 |
| `dream.py` | 每周回看：成长报告和改进建议 |
| `规矩.md` | 原样交给模型的判断规矩，示例版 |
| `skill/SKILL.md` | 给 AI 会话用的技能说明，教它什么时候记账、什么时候销账 |

## 协议

[MIT](LICENSE)
