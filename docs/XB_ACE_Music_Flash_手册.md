# XB-BOX · ACE Music Flash 使用手册（v5）

> 分工：**生成用官方两个节点**（`ACE Music Flash Generate ABC` / `Generate Music`），
> XB-BOX 只负责**写提示词**和**出歌前体检**。官方资料：`skills/acemusic/SKILL.md`、
> `docs/PROMPTING.md`、`docs/HOW_IT_WORKS.md`。

---

## 1. 它到底是什么

ACE Music Flash 是四段串联：

| 阶段 | 干什么 | 谁负责 |
|---|---|---|
| ① 计划 plan | 把 `# Caption` + `# Lyric` 变成 YAML（bpm / keyscale / timesignature / language / duration / caption） | 官方节点（我们可给 plan） |
| ② 谱面 ABC（可选） | 旋律 + 和弦的纯文本谱 | 官方节点 |
| ③ 音乐 token | 25 token/秒的语义 token | 官方节点 |
| ④ 渲染 DiT | token → 48 kHz 立体声 | `KSampler` + `VAEDecodeAudio` |

**后面三步都跟着计划走**——"风格不听话"多半是计划没被控制，不是 caption 写得不对。

官方硬规则：

- caption 必填；**caption + 歌词 ≤ 4096 字符**（超出会被静默截断歌词末尾）；
- 要钉住 **BPM / 调性 / 拍号**，只能用 `use supplied plan`；
- **计划里的 caption 会覆盖节点上的 caption**；
- 模型可能提前收尾，真实长度看 `Generate Music` 的 `seconds`；
- 官方评估渲染配方：**cfg 1.0 / 15 步 ab3**。

---

## 2. 五个 XB 节点

| 节点 | 控件 | 输出 | 作用 |
|---|---|---|---|
| 🎵 **ACE 官方范例** | 范例 / 随机 / 种子 | `caption`、`lyrics` | 官方 200 条提示词离线库 |
| 🎵 **ACE 风格描述** | 11 个下拉 | `caption` | 维度 → 英文描述段落 |
| 🎵 **ACE 歌词** | 歌词文本框 + 「➕ 添加段落标签」 | `lyrics` | 段落标签 + 编曲注记 |
| 🎵 **ACE 计划** | 模式 / BPM / 调性 / 调式 / 拍号 / 语言 | `plan` | 官方 YAML 计划（钉死速度调性） |
| 🎵 **ACE 预检** | 无 | `caption`、`lyrics`（透传） | 节点内显示两段体检结果 |

### 接线

```
ACE 官方范例 ─ caption ─┐
ACE 风格描述 ─ caption ─┼→ ACE 预检 ─ caption ─┬→ Generate ABC .caption
                        │                      └→ Generate Music .caption
ACE 官方范例 ─ lyrics ──┐
ACE 歌词     ─ lyrics ──┼→ ACE 预检 ─ lyrics ──┬→ Generate ABC .lyrics
                        │                      └→ Generate Music .lyrics
ACE 计划     ─ plan ────┴──────────────────────┬→ Generate ABC .plan（选 use supplied plan）
                                               └→ Generate Music .plan
```

> 预检是**纯透传**：不进预检也能用，只是看不到体检结果。

### 计划节点怎么接

1. 两个官方节点的 `Plan mode` 都选 **`use supplied plan`**，节点上会出现 `plan` 输入框；
2. 把「ACE 计划」的 `plan` 接到这两个输入框（各接一次）；
3. 切换 `Plan mode` 选项会让插口消失、连线掉落，切回来要重连；
4. 「自动」模式输出空字符串，核心把它当作"模型自己写"，安全。

---

## 3. 选项只保留官方措辞

风格描述节点的每个内容选项都长这样：

```
[女声] female vocal
[原声吉他] acoustic guitar
[低保真] lo-fi
```

方括号里是**中文含义**，后面是**真正写进 caption 的英文**。
曲风 / 细分风格 / 融合曲风 同样带中文含义，值仍是官方英文（`[另类摇滚] Alternative Rock`）。
只有官方文档 / 官方 200 条 `examples.json` 里**原样出现**过的措辞才会留下；
我们编的措辞（对唱、童声、说唱、气声、沙哑、空灵、丝滑、颗粒、神秘、pedal steel、
erhu、dizi、sitar…）以及整张"节奏能量"选项已删除。

出处仍可复算：`tools/_gen_ace_sources.py` 对语料做精确匹配，生成 `libs/ace_music_sources.py`。

> ⚠️ **出处可信 ≠ 模型一定照做。** ACE 对描述的理解仍是概率性的。
> 另外：20 条配方是我们按语料频次做的组合，不是官方内容。

### 段落标签与编曲注记

歌词面板的段落按钮显示「[中文]英文标签」，插入时**只取英文标签**：
`[合唱]Chorus` → 插入 `[Chorus]`。

- 官方 PROMPTING 明列：Intro / Verse 1–2 / Pre-Chorus / Chorus / Post-Chorus / Bridge /
  Breakdown / Instrumental Break / Guitar Solo / Interlude / Final Chorus / Outro
- 其余（Hook / Drop / Ad-lib / Verse 3）属社区写法，可用但不保证被稳定识别

**编曲注记更重要。** 官方 `PROMPTING.md` 原话：

> Add a short arrangement note after a dash: `[Chorus - Full Band, Stacked Harmonies]`…
> **This is how the training lyrics were tagged, and it is the most direct way to shape each part of a song.**

实测官方 200 条语料：**2189 个标签里有 1855 个（84.7%）带破折号注记**；官方 Checklist 也明确要求
「main sections have short arrangement notes」。

面板为此提供三种插入模式：

| 模式 | 操作 | 插入结果 |
|---|---|---|
| 只插标签 | 点标签 | `[Chorus]` |
| 标签 + 注记 | 先点标签选中，再点注记 | `[Chorus - Full Band, Stacked Harmonies]` |
| 只插注记 | 光标放在已有标签后，点注记 | ` - Full Band, Stacked Harmonies` |

当前模式按钮是**蓝色填充 + 白字**，其余模式为灰底。插入行为等同于**粘贴**：文本落在歌词框的光标处，
光标停在新文本之后，不换行、不抢焦点、不改变滚动位置。

注记分成五组（人声 / 编制 / 器乐 / 过渡 / 收尾，共 52 条），措辞都取自官方语料，
按钮显示 `[中文]English`（如 `[男声]Male Vocal`），插入只用英文。
面板工具栏还有 **A− / A+** 调字号、**− / +** 调界面大小（Ctrl/⌘+滚轮 同效），偏好记在浏览器里。

预检对编曲注记的规则：

- **全篇都是纯标签**（官方工作流自带的范例也是这样）→ 只在备注里提示"可加注记"，不算问题；
- **有的段落带注记、有的没带** → 才报 ⚠️「部分主段落缺编曲注记」，建议补齐或统一去掉。

---

## 4. 20 个配方（按官方 200 条语料频次）

流行摇滚 · 当代流行 · 合成器流行 · 合成器浪潮 · 迪斯科 · 电子舞曲 · 硬摇滚 · 另类摇滚 ·
朋克摇滚 · 力量金属 · 福音 · 节奏布鲁斯 · 放克 · 陷阱说唱 · 爵士 · 当代民谣 · 传统民谣 ·
乡村 · 电影配乐 · 亚洲风格

每条配方填满：曲风 / 细分风格 / 人声 / 主奏乐器 / 辅助乐器 / 情绪 / 制作 / 能量走向 / BPM。
其余 68 个细分风格仍可在下拉里手选。

---

## 5. 计划（plan）说明

官方字段：`bpm / caption / duration / keyscale / language / timesignature`。

我们只写其中四项，**故意不写**：

- `caption` —— 会覆盖风格节点的 caption；
- `duration` —— 官方节点一定会用自己控件上的时长强制覆盖这一行。

`use supplied plan` 的输出 = 你的文本（剥掉 `<think>`），**只把 `duration:` 行改成节点时长**；
模型不重写、缺的字段不补。

> ⚠️ **`language` 不能留空。** 官方 DIT 对带实词的歌词会把缺失的 `language` 直接当成 `en`
> （`comfy/text_encoders/ace_music_flash.py`）。所以计划节点的「语言」选「自动」而歌词是
> 中文 / 日文时，发音会被按英文处理；计划节点会对此给出 ⚠️ 提示，请选对应语言码。

### 三份常用模板（直接粘到官方节点的计划框，或照着重填我们的下拉）

```yaml
# 流行：100 BPM，C 大调，4/4，英文
bpm: 100
keyscale: C major
language: en
timesignature: 4
```

```yaml
# 民谣：88 BPM，B♭ 大调，4/4，中文
bpm: 88
keyscale: B♭ major
language: zh
timesignature: 4
```

```yaml
# 电子舞曲：126 BPM，A 小调，4/4，中文
bpm: 126
keyscale: A minor
language: zh
timesignature: 4
```

---

## 6. 采样参数含义（官方三阶段各自一套）

| 参数 | 含义 | 调大 | 调小 | plan / abc / music 默认 |
|---|---|---|---|---|
| `temperature` | 采样的"胆量" | 花样多、易崩 | 保守、更重复 | 1.0 / 0.7 / 1.0 |
| `top_k` | 只在概率前 K 个候选里抽 | 更多变 | 更稳 | 30 / 30 / 100 |
| `top_p` | 累积概率到 p 的候选集（先 k 后 p） | 更多变 | 更稳 | 0.9 / 0.9 / 0.95 |
| `repetition_penalty` | >1 惩罚最近出现过的 token，防复读 | 不易循环，过大则僵硬 | 容易复读 | 1.0 / 1.005 / 1.2 |
| `penalty_window` | 惩罚回看多少 token，0 = 关闭 | 管得久 | 只管近处 | 0 / 100 / 50 |
| `loop_depth` | 语言模型中段共享层重复几遍 | 更慢更强 | 快而弱 | 2 |
| `max_abc_tokens` | 谱面长度上限；调小会从最后小节截断 | — | 截断 | 8192 |

**只值得动 `music_temperature`**（1.0 → 0.85 更稳 / 1.05 更多变），其余保持默认。

---

## 7. 预检会报什么（都不阻断）

| 检查 | 会阻断吗 |
|---|---|
| caption + 歌词 > 4096（核心静默截断歌词末尾） | ❌ 不阻断，但真实影响输出 |
| 空 caption / 段落过少 / 副歌只写一次 / 纯音乐与实词矛盾 | ❌ 提醒 |
| 计划写法（拍号不是 3/4/6、BPM 越界、调性写法不认识、缺 `language`…） | ❌ 提醒（计划节点内也会提示） |
| 歌词为空（纯音乐）/ 全是纯标签（无编曲注记） | ℹ️ 只作提示，不算问题 |

预检报告示例：

```
【ACE 预检】

歌词 ⚠️ 有待改进：
· 副歌只出现一次：官方明确「词写一次就唱一次」，重复副歌要把词再写一遍

设定 ✅ 通过验证
· caption + 歌词 = 227 / 4096 字符
```

---

## 8. KSampler 三档预设（官方评估 / 快速 / 高质）

| 档位 | sampler | steps | cfg | 场景 |
|---|---|---|---|---|
| 官方评估（默认） | `ab3`（没有则 `euler`） | 15 | 1.0 | 官方测试配方 |
| 快速预览 | `euler` | 8 | 1.0 | 试提示词、试 seed |
| 高质 | `euler` | 50 | 1.0 | 定稿（先 A/B cfg 1.0 vs 5.0） |

---

## 9. 常见坑

1. **caption 空着也能出歌** —— 模型会凭歌词猜风格。
2. **caption + 歌词超 4096** —— 静默截断，通常截掉歌词末尾（预检会报）。
3. **在 caption 里写 BPM / 调性** —— 只是建议；要钉死用「ACE 计划」。
4. **计划里写 caption** —— 会覆盖风格节点，改 caption 不生效时先看这里。
5. **两个官方节点 Plan mode / 计划不一致** —— 计划、谱面、音乐三者错位。
6. **latent 长度用 duration 手填** —— 必须用 `Generate Music` 的 `seconds`。
7. **`batch_size > 1` 当成多首不同的歌** —— 只是不同渲染噪声。
8. **`max_abc_tokens` 调小** —— 谱面从最后小节被截断，没有报错。
9. **以为副歌写一次会自动重复** —— 不会，要把词再写一遍。
10. **纯音乐只改 caption** —— 歌词必须留空或只有标签，否则仍会唱。
11. **模型提前结束** —— 以 `seconds` / 实际音频为准。
12. **cfg 5 / 50 步** —— 偏离官方评估配方（cfg 1.0 / 15 步），先做 A/B。
