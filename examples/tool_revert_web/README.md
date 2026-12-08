# 工具撤销测试页

一个 DeepAgent 在你指定的目录里干活。每轮结束后，右侧按轮列出每次工具调用改了什么、怎么撤销；
勾选后看撤销单，确认才执行。模型自己调用 `revert_operations` 请求撤销时，页面弹出撤销单等你同意。
设计见 `.agents/agent-docs/designs/active/D-20261129-1937-tool-undo/design.md`，契约见 `specs/harness/S_20_tool-undo.md`。

```bash
.venv/bin/python examples/tool_revert_web/app.py --workspace ~/revert-demo
# 打开 http://127.0.0.1:8765，在「模型设置」里填厂商、API 地址、模型名和 key
```

保存模型时先用一句短消息试调一次，失败就在设置框里显示原因。key 只留在服务进程的内存里：不写文件，
页面也拿不回来；只换模型名时 key 可以留空，换了厂商或地址就要重填，旧 key 不会发给新地址。
已有对话时换模型会开新会话，旧会话的撤销记录保留。

也可以启动时给模型：`--llm-config path/to/llm.yaml`（`endpoints: [{provider, api_base, api_key, models: [...]}]`），
或环境变量 `OPENJIUWEN_API_BASE`、`OPENJIUWEN_API_KEY`、`OPENJIUWEN_MODEL`。
撤销记录默认存在 `~/.openjiuwen/revert-demo`（`--storage` 可改）。

**注意**：智能体的 shell 不设命令白名单，可以在工作区里执行任何命令。请用一个可以随便改的目录。

可以这样试：

1. "在当前目录创建 hello.txt 写入 hello，再建 notes/ 目录放两个笔记文件" → 清单出现一项或几项，撤销后文件消失。
2. "把 hello.txt 改成 world" 两次（分两轮）→ 只勾第一次那项，确认框会把第二次连带进来。
3. 在编辑器里手改 hello.txt 后再撤销 → 确认框标出"有人为改动，撤销会覆盖或删除：hello.txt（改过）"；确认后照样写回改前内容。
4. "用 python3 -m venv .venv 建虚拟环境并装 requests"（需要联网）→ 撤销会卸载；清单里的撤销项灰显，不能再撤。
5. "你刚才装错了，帮我撤销" → 模型调用 `revert_operations`，页面弹出撤销单，你同意才执行。
